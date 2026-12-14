"""
Stage 2: Intent claim ordering & failure-path safety tests.
"""

from concurrent.futures import ThreadPoolExecutor

import pytest

from app.database.models import load_broker_orders
from app.trading import intent_manager
from app.trading.execution import TradeExecution
from app.trading.models import ExecutionResult
from tests.test_deferred_execution import (
    CALM,
    Sides,
    at,
    bar,
    get_position,
    intents,
    journal_rows,
    make_runner,
    order_ids,
    step,
)


def test_claim_not_called_when_stop_validation_fails(monkeypatch):
    runner = make_runner()
    step(runner, Sides("LONG"), 0)

    claim_calls = []
    original_claim = intent_manager.claim_for_execution

    def spy_claim(intent_id: str) -> bool:
        claim_calls.append(intent_id)
        return original_claim(intent_id)

    def broken_stop(**kwargs):
        raise ValueError("invalid stop inputs")

    monkeypatch.setattr(intent_manager, "claim_for_execution", spy_claim)
    monkeypatch.setattr(runner.stop_policy, "calculate", broken_stop)

    result = step(runner, Sides("FLAT"), 1)

    assert result.action == "INTENT_FAILED"
    assert "stop could not be calculated" in result.reason
    assert claim_calls == []
    assert [i.status for i in intents()] == ["PENDING"]
    assert get_position(runner) is None
    assert load_broker_orders() == []


def test_reversal_close_exception_after_claim_leaves_executing_and_no_close_order(
    monkeypatch,
):
    runner = make_runner()

    step(runner, Sides("LONG"), 0)
    step(runner, Sides("SHORT"), 1)

    first_intent, second_intent = intents()
    assert first_intent.status == "EXECUTED"
    assert second_intent.status == "PENDING"

    def crashing_close(**kwargs):
        raise RuntimeError("broker close crashed mid-flight")

    monkeypatch.setattr(runner.execution_engine, "close_position", crashing_close)

    with pytest.raises(RuntimeError, match="broker close crashed mid-flight"):
        step(runner, Sides("FLAT"), 2)

    reloaded_second = intent_manager.get_intent(second_intent.intent_id)
    assert reloaded_second.status == "EXECUTING"
    assert reloaded_second.executing_at is not None
    assert order_ids() == [f"{first_intent.intent_id}:open"]
    assert get_position(runner).side == "LONG"


def test_reversal_open_exception_after_close_leaves_executing_with_close_in_ledger(
    monkeypatch,
):
    runner = make_runner()

    step(runner, Sides("LONG"), 0)
    step(runner, Sides("SHORT"), 1)

    first_intent, second_intent = intents()

    def crashing_open(**kwargs):
        raise RuntimeError("broker open crashed after reversal close")

    monkeypatch.setattr(runner.execution_engine, "open_position", crashing_open)

    with pytest.raises(RuntimeError, match="broker open crashed after reversal close"):
        step(runner, Sides("FLAT"), 2)

    reloaded_second = intent_manager.get_intent(second_intent.intent_id)
    assert reloaded_second.status == "EXECUTING"
    assert get_position(runner) is None
    assert order_ids() == [
        f"{first_intent.intent_id}:open",
        f"{second_intent.intent_id}:close",
    ]
    rows = journal_rows()
    assert len(rows) == 1
    assert rows[0]["trade_id"] == first_intent.intent_id
    assert rows[0]["exit_reason"] == "strategy reversal"


def test_open_succeeds_entry_bar_stop_fails_keeps_executed_and_retries_next_candle(
    monkeypatch,
):
    runner = make_runner()
    bars = [
        bar(0, 100.0, 101.0, 99.0, 100.0),
        bar(1, 100.0, 101.0, 97.0, 98.0),  # breaches 98.5 stop on entry bar
        bar(2, 98.0, 99.0, 97.5, 98.0),    # next candle re-evaluates stop
    ]

    step(runner, Sides("LONG", atr=1.0), 0, bars)

    original_close = runner.execution_engine.close_position
    close_attempts = {"count": 0}

    def fail_once_close(**kwargs):
        close_attempts["count"] += 1
        if close_attempts["count"] == 1:
            return TradeExecution(
                result=ExecutionResult(
                    success=False,
                    symbol="BTCUSDT",
                    side="SELL",
                    quantity=0.0,
                    execution_price=0.0,
                    fee=0.0,
                    timestamp=at(1),
                    reason="transient stop close error",
                )
            )
        return original_close(**kwargs)

    monkeypatch.setattr(runner.execution_engine, "close_position", fail_once_close)

    result_bar1 = step(runner, Sides("FLAT"), 1, bars)

    assert result_bar1.action == "INTENT_EXECUTED"
    assert "entry-bar stop close failed" in result_bar1.reason
    assert intents()[0].status == "EXECUTED"
    assert get_position(runner) is not None

    # Next candle re-evaluates the stop and closes the open position.
    result_bar2 = step(runner, Sides("FLAT"), 2, bars)

    assert result_bar2.action == "CLOSE"
    assert result_bar2.reason == "stop loss"
    assert get_position(runner) is None
    assert len(journal_rows()) == 1


def test_concurrent_claim_allows_only_one_winner():
    runner = make_runner()
    step(runner, Sides("LONG"), 0)

    intent_id = intents()[0].intent_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(intent_manager.claim_for_execution, intent_id)
        f2 = pool.submit(intent_manager.claim_for_execution, intent_id)
        results = [f1.result(), f2.result()]

    assert sorted(results) == [False, True]
    assert intent_manager.get_intent(intent_id).status == "EXECUTING"
