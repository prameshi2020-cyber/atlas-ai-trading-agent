"""
Deferred (strict next-candle) execution: runner-level behaviour.

Contract under test:
  * a signal from closed candle S executes only at the OPEN of S + timeframe,
    only when that candle is the newest in the batch, otherwise the intent
    EXPIRES; nothing ever executes on a historical candle;
  * reversals close then open, with separate trade identities;
  * an execution candle's own range is checked against the stop;
  * every order still passes through the RiskManager and the broker;
  * an ambiguous (EXECUTING) outcome fails closed.

Everything runs against the isolated per-test database from conftest.
"""

import dataclasses
import sqlite3
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from app.analysis.backtest import BacktestEngine
from app.database import connection as connection_module
from app.database.models import load_broker_orders
from app.risk.manager import RiskManager
from app.risk.models import RiskConfig
from app.strategy.stop_policy import StopPolicy
from app.trading import intent_manager
from app.trading.broker import PaperBroker
from app.trading.execution import ExecutionEngine, TradeExecution
from app.trading.journal import initialize_trade_journal
from app.trading.models import ExecutionResult
from app.trading.position_manager import PositionManager
from app.trading.runner import PaperTradingRunner

from tests.test_backtest_execution import ScriptedStrategy, make_row
from tests.test_runner import TradingSignal


T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def at(minute: int) -> datetime:
    return T0 + timedelta(minutes=minute)


def bar(minute, o, h, l, c, timeframe="1m"):
    return {
        "open": o,
        "high": h,
        "low": l,
        "close": c,
        "timeframe": timeframe,
        "timestamp": at(minute),
    }


# Quiet bars that never touch a stop for the sizes used below.
CALM = [
    bar(0, 100.0, 101.0, 99.0, 100.0),
    bar(1, 100.0, 101.0, 99.5, 100.0),
    bar(2, 101.0, 101.5, 100.5, 101.0),
    bar(3, 101.0, 101.5, 100.5, 101.0),
]


class Sides:
    """Returns a scripted side per generate_signal call."""

    def __init__(self, *sides, atr=2.0):
        self.sides = list(sides)
        self.atr = atr
        self.calls = 0

    def generate_signal(self, *, symbol, candles):
        side = self.sides[min(self.calls, len(self.sides) - 1)]
        self.calls += 1
        return TradingSignal(
            symbol=symbol,
            side=side,
            price=candles[-1].close,
            timestamp=candles[-1].timestamp,
            atr=None if side == "FLAT" else self.atr,
        )


def make_runner(*, risk_config=None, cash=10_000.0) -> PaperTradingRunner:
    broker = PaperBroker(initial_cash=cash, fee_rate=0.001)

    risk_manager = RiskManager(
        initial_equity=cash,
        config=risk_config
        or RiskConfig(
            risk_per_trade=0.01,
            maximum_position_pct=1.0,
            minimum_position_size=0.0,
            max_concurrent_positions=3,
            daily_loss_limit_pct=0.05,
            max_drawdown_pct=0.10,
        ),
    )

    initialize_trade_journal()

    return PaperTradingRunner(
        execution_engine=ExecutionEngine(
            broker=broker,
            risk_manager=risk_manager,
            position_manager=PositionManager(),
        ),
        stop_policy=StopPolicy(atr_multiplier=1.5),
        defer_execution=True,
    )


def step(runner, strategy, upto: int, bars=None, symbol="BTCUSDT"):
    """Process bars[0..upto] with `now` set to the newest bar's time."""
    bars = bars or CALM

    return runner.process_candles(
        symbol=symbol,
        candles=bars[: upto + 1],
        strategy=strategy,
        timestamp=bars[upto]["timestamp"],
    )


def intents():
    return intent_manager.load_pending_intents()


def journal_rows():
    raw = sqlite3.connect(connection_module.DATABASE_PATH)
    raw.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in raw.execute("SELECT * FROM trade_journal ORDER BY id")]
    finally:
        raw.close()


def order_ids():
    return [row["order_id"] for row in load_broker_orders()]


def get_position(runner, symbol="BTCUSDT"):
    return runner.execution_engine.position_manager.get_position(symbol)


# ---------------------------------------------------------------------------
# Startup / initialisation
# ---------------------------------------------------------------------------


def test_first_deferred_call_works_on_a_fresh_database(monkeypatch, tmp_path):
    monkeypatch.setattr(
        connection_module, "DATABASE_PATH", tmp_path / "fresh.db"
    )
    monkeypatch.setattr(connection_module, "DATA_DIR", tmp_path)

    runner = make_runner()

    raw = sqlite3.connect(connection_module.DATABASE_PATH)
    tables = {
        r[0]
        for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    raw.close()

    assert "pending_intents" not in tables

    result = step(runner, Sides("LONG"), 0)

    assert result.action == "PERSISTED_INTENT"
    assert [i.status for i in intents()] == ["PENDING"]


# ---------------------------------------------------------------------------
# Eligibility and expiry
# ---------------------------------------------------------------------------


def test_intent_executes_only_at_the_immediate_successor_open():
    runner = make_runner()
    strategy = Sides("LONG", "FLAT")

    step(runner, strategy, 0)
    result = step(runner, strategy, 1)

    assert result.action == "INTENT_EXECUTED"

    position = get_position(runner)

    assert position.entry_price == 100.0  # bar 1 open
    assert position.entry_time == at(1)


def test_intent_waits_while_the_successor_has_not_arrived():
    runner = make_runner()
    strategy = Sides("LONG")

    step(runner, strategy, 0)

    for _ in range(3):
        step(runner, strategy, 0)

    assert [i.status for i in intents()] == ["PENDING"]
    assert get_position(runner) is None
    assert order_ids() == []


def test_missing_successor_expires_the_intent_instead_of_using_a_later_open():
    runner = make_runner()
    strategy = Sides("LONG", "FLAT")

    step(runner, strategy, 0)

    # Bar 1 never arrives; the next batch jumps from bar 0 to bar 2.
    gapped = [CALM[0], CALM[2]]

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=gapped,
        strategy=strategy,
        timestamp=at(2),
    )

    stored = intents()

    assert stored[0].status == "EXPIRED"
    assert "historical candle" in stored[0].reason
    assert get_position(runner) is None
    assert order_ids() == []
    assert result.action in {"HOLD", "PERSISTED_INTENT"}


def test_stale_intent_is_never_executed_on_a_historical_candle_in_the_batch():
    """
    The batch still CONTAINS the intent's successor (bar 1), but the newest
    candle is bar 3: the execution candle already passed, so the intent
    expires and nothing fills at bar 1's historical open.
    """
    runner = make_runner()

    step(runner, Sides("LONG"), 0)

    result = step(runner, Sides("FLAT"), 3)

    first = intents()[0]

    assert first.status == "EXPIRED"
    assert get_position(runner) is None
    assert order_ids() == []
    assert runner.execution_engine.broker.cash == 10_000.0
    assert result.action == "HOLD"


def test_expiring_a_stale_intent_does_not_touch_broker_or_risk_state():
    runner = make_runner()
    risk = runner.execution_engine.risk_manager

    step(runner, Sides("LONG"), 0)

    before = dataclasses.asdict(risk.state)

    step(runner, Sides("FLAT"), 3)

    assert dataclasses.asdict(risk.state) == before
    assert runner.execution_engine.broker.positions == {}
    assert load_broker_orders() == []


def test_an_expired_intent_cannot_be_revived_by_later_batches():
    runner = make_runner()
    strategy = Sides("LONG", "FLAT")

    step(runner, strategy, 0)
    step(runner, Sides("FLAT"), 3)

    for upto in (3, 3, 3):
        step(runner, Sides("FLAT"), upto)

    assert [i.status for i in intents()] == ["EXPIRED"]
    assert get_position(runner) is None


def test_stale_intent_cannot_reset_the_daily_loss_counters():
    runner = make_runner()
    risk = runner.execution_engine.risk_manager

    day2 = at(0) + timedelta(days=1)

    risk.update_equity(equity=10_000.0, timestamp=day2)
    risk.record_realized_pnl(pnl=-250.0, timestamp=day2)

    step(runner, Sides("LONG"), 0)  # intent sourced on the earlier day
    step(runner, Sides("FLAT"), 3)

    assert risk.state.current_day == day2.date().isoformat()
    assert risk.state.realized_daily_pnl == pytest.approx(-250.0)


# ---------------------------------------------------------------------------
# Input validation (fail closed, no side effects)
# ---------------------------------------------------------------------------


def _assert_rejected_with_no_side_effects(runner, result, fragment):
    assert result.action == "REJECT"
    assert fragment in result.reason
    assert intents() == []
    assert get_position(runner) is None
    assert load_broker_orders() == []


def test_naive_candle_timestamps_are_rejected():
    runner = make_runner()
    naive = dict(CALM[0], timestamp=datetime(2026, 1, 1, 12, 0))

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=[naive],
        strategy=Sides("LONG"),
        timestamp=T0,
    )

    _assert_rejected_with_no_side_effects(runner, result, "timezone-aware")


def test_naive_call_timestamp_is_rejected():
    runner = make_runner()

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=[CALM[0]],
        strategy=Sides("LONG"),
        timestamp=datetime(2026, 1, 1, 12, 0),
    )

    _assert_rejected_with_no_side_effects(runner, result, "timezone-aware")


def test_unknown_timeframe_is_rejected():
    runner = make_runner()
    candle = dict(CALM[0])
    del candle["timeframe"]

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=[candle],
        strategy=Sides("LONG"),
        timestamp=T0,
    )

    _assert_rejected_with_no_side_effects(runner, result, "unsupported")


def test_out_of_order_candles_are_rejected_not_sorted():
    runner = make_runner()

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=[CALM[1], CALM[0]],
        strategy=Sides("LONG"),
        timestamp=T0,
    )

    _assert_rejected_with_no_side_effects(runner, result, "chronological")


def test_duplicate_candle_timestamps_are_rejected():
    runner = make_runner()

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=[CALM[0], CALM[0]],
        strategy=Sides("LONG"),
        timestamp=T0,
    )

    _assert_rejected_with_no_side_effects(runner, result, "chronological")


def test_mixed_timeframes_are_rejected():
    runner = make_runner()

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=[CALM[0], dict(CALM[1], timeframe="5m")],
        strategy=Sides("LONG"),
        timestamp=T0,
    )

    _assert_rejected_with_no_side_effects(runner, result, "single timeframe")


# ---------------------------------------------------------------------------
# Signals are never skipped; same-side signals create no intent
# ---------------------------------------------------------------------------


def test_signal_on_the_execution_candle_is_still_evaluated():
    runner = make_runner()
    strategy = Sides("LONG", "SHORT")

    step(runner, strategy, 0)
    result = step(runner, strategy, 1)

    assert result.action == "INTENT_EXECUTED"
    assert "pending intent persisted" in result.reason

    statuses = {i.source_candle_timestamp: i.status for i in intents()}

    assert statuses == {at(0): "EXECUTED", at(1): "PENDING"}


def test_same_side_signal_with_a_matching_position_creates_no_intent():
    runner = make_runner()
    strategy = Sides("LONG")

    step(runner, strategy, 0)
    step(runner, strategy, 1)

    for upto in (2, 3):
        result = step(runner, strategy, upto)

        assert result.action == "HOLD"
        assert result.reason == "existing position matches signal"

    assert [i.status for i in intents()] == ["EXECUTED"]
    assert order_ids() == [intents()[0].intent_id + ":open"]


def test_pending_intent_whose_side_already_matches_is_cancelled_not_executed():
    runner = make_runner()

    step(runner, Sides("LONG"), 0)

    # A LONG position appears from another path before the successor arrives.
    runner.execution_engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=T0,
    )

    step(runner, Sides("FLAT"), 1)

    stored = intents()[0]

    assert stored.status == "CANCELLED"
    assert order_ids() == []  # no second order was sent


# ---------------------------------------------------------------------------
# Reversal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "first, second, quantity_sign",
    [("LONG", "SHORT", -1), ("SHORT", "LONG", 1)],
)
def test_reversal_closes_then_opens_with_separate_identities(
    first, second, quantity_sign
):
    runner = make_runner()

    step(runner, Sides(first), 0)
    step(runner, Sides(second), 1)  # executes `first`, persists `second`
    result = step(runner, Sides("FLAT"), 2)  # executes the reversal

    assert result.action == "INTENT_EXECUTED"

    first_intent, second_intent = intents()

    assert first_intent.status == "EXECUTED"
    assert second_intent.status == "EXECUTED"

    position = get_position(runner)

    assert position.side == second
    assert position.trade_id == second_intent.intent_id
    assert position.entry_price == 101.0  # bar 2 open
    assert position.entry_time == at(2)

    assert first_intent.trade_id == first_intent.intent_id
    assert second_intent.trade_id == second_intent.intent_id
    assert second_intent.closed_trade_id == first_intent.intent_id

    rows = journal_rows()

    assert len(rows) == 1
    assert rows[0]["trade_id"] == first_intent.intent_id
    assert rows[0]["side"] == first
    assert rows[0]["exit_reason"] == "strategy reversal"
    assert rows[0]["entry_price"] == 100.0
    assert rows[0]["exit_price"] == 101.0
    assert datetime.fromisoformat(rows[0]["entry_time"]) == at(1)
    assert datetime.fromisoformat(rows[0]["exit_time"]) == at(2)

    assert order_ids() == [
        f"{first_intent.intent_id}:open",
        f"{second_intent.intent_id}:close",
        f"{second_intent.intent_id}:open",
    ]

    broker_quantity = runner.execution_engine.broker.positions["BTCUSDT"]

    assert broker_quantity * quantity_sign > 0


def test_reversal_open_failure_preserves_the_completed_close():
    """
    A tiny daily-loss limit halts trading the moment the reversal's close
    realises its loss, so the open leg is rejected by the RiskManager. The
    closed trade must stand and the intent must be FAILED with the reason.
    """
    runner = make_runner(
        risk_config=RiskConfig(
            risk_per_trade=0.01,
            maximum_position_pct=1.0,
            minimum_position_size=0.0,
            max_concurrent_positions=3,
            daily_loss_limit_pct=0.0005,
            max_drawdown_pct=0.50,
        )
    )

    bars = [
        bar(0, 100.0, 101.0, 99.0, 100.0),
        bar(1, 100.0, 101.0, 99.5, 100.0),
        bar(2, 98.0, 99.0, 97.5, 98.0),  # reversal fills 2% lower
    ]

    step(runner, Sides("LONG"), 0, bars)
    step(runner, Sides("SHORT"), 1, bars)
    result = step(runner, Sides("FLAT"), 2, bars)

    assert result.action == "INTENT_FAILED"

    first_intent, second_intent = intents()

    assert second_intent.status == "FAILED"
    assert "reversal close completed" in second_intent.reason
    assert second_intent.closed_trade_id == first_intent.intent_id
    assert second_intent.trade_id is None

    assert get_position(runner) is None
    # (the broker keeps a 0.0 entry in memory after a full close; the
    # persisted state filters it. Flat is what matters.)
    assert runner.execution_engine.broker.positions.get("BTCUSDT", 0.0) == 0.0

    rows = journal_rows()

    assert [r["trade_id"] for r in rows] == [first_intent.intent_id]
    assert rows[0]["exit_reason"] == "strategy reversal"

    assert order_ids() == [
        f"{first_intent.intent_id}:open",
        f"{second_intent.intent_id}:close",
    ]


def test_reversal_close_failure_fails_the_intent_and_keeps_the_position(
    monkeypatch,
):
    runner = make_runner()

    step(runner, Sides("LONG"), 0)
    step(runner, Sides("SHORT"), 1)

    engine = runner.execution_engine

    def failing_close(**kwargs):
        return TradeExecution(
            result=ExecutionResult(
                success=False,
                symbol="BTCUSDT",
                side="SELL",
                quantity=0.0,
                execution_price=0.0,
                fee=0.0,
                timestamp=at(2),
                reason="boom",
            )
        )

    monkeypatch.setattr(engine, "close_position", failing_close)

    result = step(runner, Sides("FLAT"), 2)

    assert result.action == "INTENT_FAILED"

    second = intents()[1]

    assert second.status == "FAILED"
    assert second.reason == "reversal close failed: boom"
    assert second.closed_trade_id is None
    assert get_position(runner).side == "LONG"
    assert journal_rows() == []
    assert order_ids() == [f"{intents()[0].intent_id}:open"]


# ---------------------------------------------------------------------------
# Stops
# ---------------------------------------------------------------------------


def test_entry_bar_stop_is_evaluated_on_the_execution_candle():
    runner = make_runner()
    bars = [
        bar(0, 100.0, 101.0, 99.0, 100.0),
        bar(1, 100.0, 101.0, 97.0, 98.0),  # low pierces the 98.5 stop
    ]

    step(runner, Sides("LONG", atr=1.0), 0, bars)
    result = step(runner, Sides("FLAT"), 1, bars)

    assert result.action == "INTENT_EXECUTED"
    assert "stopped out on the execution candle" in result.reason
    assert get_position(runner) is None

    intent = intents()[0]

    assert intent.status == "EXECUTED"
    assert order_ids() == [f"{intent.intent_id}:open", f"{intent.intent_id}:stop"]

    rows = journal_rows()

    assert len(rows) == 1
    assert rows[0]["trade_id"] == intent.intent_id
    assert rows[0]["exit_reason"] == "stop loss"
    assert rows[0]["entry_price"] == 100.0
    assert rows[0]["exit_price"] == pytest.approx(98.5)
    assert datetime.fromisoformat(rows[0]["exit_time"]) == at(1)

    # Replaying the same batch changes nothing.
    cash = runner.execution_engine.broker.cash
    step(runner, Sides("FLAT"), 1, bars)

    assert runner.execution_engine.broker.cash == cash
    assert len(journal_rows()) == 1
    assert len(load_broker_orders()) == 2


def test_stop_is_found_even_if_the_breaching_candle_is_not_the_latest():
    """
    Covers the crash window between opening and the entry-bar stop check, and
    candles missed while the process was down: scanning starts at the entry
    candle, so the breach is found regardless of polling cadence.
    """
    runner = make_runner()
    bars = [
        bar(0, 100.0, 101.0, 99.0, 100.0),
        bar(1, 100.0, 101.0, 97.0, 98.0),  # breach on the entry candle
        bar(2, 98.0, 99.0, 97.5, 98.5),
        bar(3, 98.5, 99.0, 98.0, 98.5),
    ]

    runner.execution_engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=98.5,
        timestamp=at(1),
        trade_id="manual",
    )

    result = step(runner, Sides("FLAT"), 3, bars)

    assert result.action == "CLOSE"
    assert result.reason == "stop loss"
    assert get_position(runner) is None

    rows = journal_rows()

    assert len(rows) == 1
    assert rows[0]["exit_price"] == pytest.approx(98.5)
    assert datetime.fromisoformat(rows[0]["exit_time"]) == at(1)


def test_stop_gap_fills_at_the_candle_open_not_the_stop():
    runner = make_runner()
    bars = [
        bar(0, 100.0, 101.0, 99.0, 100.0),
        bar(1, 100.0, 101.0, 99.5, 100.0),
        bar(2, 97.0, 98.0, 96.0, 97.0),  # opens below the 98.5 stop
    ]

    step(runner, Sides("LONG", atr=1.0), 0, bars)
    step(runner, Sides("FLAT"), 1, bars)
    result = step(runner, Sides("FLAT"), 2, bars)

    assert result.action == "CLOSE"
    assert journal_rows()[0]["exit_price"] == pytest.approx(97.0)


def test_stop_has_priority_over_an_eligible_entry_on_the_same_candle():
    runner = make_runner()
    bars = [
        bar(0, 100.0, 101.0, 99.0, 100.0),
        bar(1, 100.0, 101.0, 99.5, 100.0),
        bar(2, 100.0, 100.5, 98.0, 99.0),  # breaches the 97 stop? see atr
    ]

    # atr=2.0 -> stop = 100 - 3 = 97; make the breach unmistakable.
    bars[2] = bar(2, 100.0, 100.5, 96.0, 99.0)

    strategy = Sides("LONG", "SHORT", "FLAT")

    step(runner, strategy, 0, bars)
    step(runner, strategy, 1, bars)  # executes LONG, persists SHORT
    result = step(runner, strategy, 2, bars)

    assert result.action == "CLOSE"
    assert get_position(runner) is None

    first, second = intents()

    assert first.status == "EXECUTED"
    assert second.status == "EXPIRED"
    assert "stopped out" in second.reason
    # No SHORT was opened on the candle that stopped the LONG out.
    assert order_ids() == [
        f"{first.intent_id}:open",
        f"stop:{first.intent_id}",
    ]


# ---------------------------------------------------------------------------
# Risk and broker controls
# ---------------------------------------------------------------------------


def test_every_deferred_execution_passes_through_the_risk_manager():
    runner = make_runner()
    risk = runner.execution_engine.risk_manager
    calls = []
    original = risk.evaluate_trade

    def spy(**kwargs):
        calls.append(kwargs)
        return original(**kwargs)

    risk.evaluate_trade = spy

    step(runner, Sides("LONG"), 0)
    step(runner, Sides("FLAT"), 1)

    assert len(calls) == 1
    assert calls[0]["entry_price"] == 100.0
    assert calls[0]["timestamp"] == at(1)


def test_halted_risk_manager_fails_the_intent_and_sends_no_order():
    runner = make_runner()
    risk = runner.execution_engine.risk_manager

    step(runner, Sides("LONG"), 0)

    risk.state.halted = True
    risk.state.halt_reason = "manual halt for test"

    result = step(runner, Sides("FLAT"), 1)

    assert result.action == "INTENT_FAILED"

    stored = intents()[0]

    assert stored.status == "FAILED"
    assert "halt" in stored.reason.lower()
    assert get_position(runner) is None
    assert load_broker_orders() == []
    assert runner.execution_engine.broker.cash == 10_000.0


def test_deferred_orders_reach_the_broker_with_deterministic_order_ids(
    monkeypatch,
):
    runner = make_runner()
    broker = runner.execution_engine.broker
    sent = []
    original = broker.execute_market_order

    def spy(**kwargs):
        sent.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(broker, "execute_market_order", spy)

    step(runner, Sides("LONG"), 0)
    step(runner, Sides("FLAT"), 1)

    intent_id = intents()[0].intent_id

    assert len(sent) == 1
    assert sent[0]["order_id"] == f"{intent_id}:open"
    assert sent[0]["side"] == "BUY"
    assert sent[0]["price"] == 100.0
    assert sent[0]["timestamp"] == at(1)


# ---------------------------------------------------------------------------
# Ambiguity fails closed
# ---------------------------------------------------------------------------


def test_exception_during_execution_leaves_the_intent_executing(monkeypatch):
    runner = make_runner()

    step(runner, Sides("LONG"), 0)

    def crash(**kwargs):
        raise RuntimeError("process died mid-order")

    monkeypatch.setattr(runner.execution_engine.broker, "execute_market_order", crash)

    with pytest.raises(RuntimeError):
        step(runner, Sides("FLAT"), 1)

    stuck = intents()[0]

    assert stuck.status == "EXECUTING"
    assert stuck.executing_at is not None


def test_executing_intent_blocks_further_processing_and_is_never_retried(
    monkeypatch,
):
    runner = make_runner()

    step(runner, Sides("LONG"), 0)

    intent_id = intents()[0].intent_id
    assert intent_manager.claim_for_execution(intent_id) is True

    result = step(runner, Sides("LONG"), 1)

    assert result.action == "REJECT"
    assert intent_id in result.reason
    assert "EXECUTING" in result.reason
    assert [i.status for i in intents()] == ["EXECUTING"]
    assert get_position(runner) is None
    assert load_broker_orders() == []


def test_replayed_order_leaves_the_intent_executing_and_requires_reconciliation():
    runner = make_runner()

    step(runner, Sides("LONG"), 0)

    intent_id = intents()[0].intent_id

    # The broker already applied this order (a crash after the broker commit).
    runner.execution_engine.broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=10.0,
        price=100.0,
        timestamp=at(1),
        order_id=f"{intent_id}:open",
    )

    cash = runner.execution_engine.broker.cash

    result = step(runner, Sides("FLAT"), 1)

    assert result.action == "RECONCILE_REQUIRED"
    assert intents()[0].status == "EXECUTING"
    assert get_position(runner) is None
    assert runner.execution_engine.broker.cash == cash
    assert len(load_broker_orders()) == 1


# ---------------------------------------------------------------------------
# Documented divergences from Backtest (existing behaviour, asserted)
# ---------------------------------------------------------------------------


def test_documented_divergence_paper_has_no_take_profit():
    runner = make_runner()
    bars = [
        bar(0, 100.0, 101.0, 99.0, 100.0),
        bar(1, 100.0, 101.0, 99.5, 100.0),
        bar(2, 100.0, 250.0, 99.5, 240.0),  # far beyond any 3-ATR target
    ]

    step(runner, Sides("LONG", atr=1.0), 0, bars)
    step(runner, Sides("FLAT"), 1, bars)
    step(runner, Sides("FLAT"), 2, bars)

    assert get_position(runner) is not None
    assert journal_rows() == []


def test_documented_divergence_paper_fills_without_slippage():
    runner = make_runner()

    step(runner, Sides("LONG"), 0)
    step(runner, Sides("FLAT"), 1)

    ledger = load_broker_orders()

    assert ledger[0]["price"] == 100.0  # exactly the candle open
    assert get_position(runner).entry_price == 100.0


def test_documented_divergence_backtest_defaults_include_take_profit_and_slippage():
    import inspect

    parameters = inspect.signature(BacktestEngine.__init__).parameters

    assert parameters["take_profit_atr"].default == 3.0
    assert parameters["slippage_pct"].default == 0.05
    assert parameters["stop_loss_atr"].default == 1.5
    assert parameters["fee_pct"].default == 0.10


# ---------------------------------------------------------------------------
# Parity with the Backtest reference (stop-only, no fees, no slippage)
# ---------------------------------------------------------------------------


def run_backtest(bars):
    rows = [
        make_row(pd.Timestamp(b["timestamp"]), b["open"], b["high"], b["low"], b["close"], atr=2.0)
        for b in bars
    ]

    engine = BacktestEngine(
        strategy=ScriptedStrategy(["BUY"] + ["HOLD"] * (len(bars) - 2)),
        initial_capital=10_000.0,
        fee_pct=0.0,
        slippage_pct=0.0,
        stop_loss_atr=1.5,
        take_profit_atr=None,
    )

    return engine.run(symbol="BTCUSDT", features=pd.DataFrame(rows)).trades


def run_paper(bars):
    runner = make_runner()

    step(runner, Sides("LONG", atr=2.0), 0, bars)

    for upto in range(1, len(bars)):
        step(runner, Sides("FLAT"), upto, bars)

    return journal_rows()


def assert_same_trade(backtest_trade, paper_row):
    assert pd.Timestamp(backtest_trade.entry_time) == pd.Timestamp(
        datetime.fromisoformat(paper_row["entry_time"])
    )
    assert pd.Timestamp(backtest_trade.exit_time) == pd.Timestamp(
        datetime.fromisoformat(paper_row["exit_time"])
    )
    assert backtest_trade.entry_price == pytest.approx(paper_row["entry_price"])
    assert backtest_trade.exit_price == pytest.approx(paper_row["exit_price"])
    assert backtest_trade.exit_reason == "STOP_LOSS"
    assert paper_row["exit_reason"] == "stop loss"
    assert backtest_trade.side == paper_row["side"]


def test_parity_stop_on_a_later_bar_matches_backtest():
    bars = [
        bar(0, 100.0, 100.0, 100.0, 100.0),
        bar(1, 100.0, 101.0, 99.0, 100.0),   # entry bar, stop 97 untouched
        bar(2, 99.0, 99.5, 96.0, 97.0),      # breaches 97, opens above it
    ]

    backtest_trades = run_backtest(bars)
    paper_rows = run_paper(bars)

    assert len(backtest_trades) == 1
    assert len(paper_rows) == 1

    assert backtest_trades[0].entry_price == 100.0
    assert backtest_trades[0].exit_price == pytest.approx(97.0)

    assert_same_trade(backtest_trades[0], paper_rows[0])


# ---------------------------------------------------------------------------
# Zero-equity deferred execution regression
# ---------------------------------------------------------------------------


def test_zero_equity_long_deferred_intent_does_not_remain_executing():
    """
    Zero-equity LONG attempt should mark intent FAILED, not leave it EXECUTING.

    This test reproduces the actual zero-equity validation path by setting
    broker cash to 0 after persisting the intent, which causes
    RiskManager.update_equity() to raise ValueError("equity must be greater than zero").
    The runner's exception handler should catch this and mark the intent FAILED.
    """
    # Start with normal cash
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)

    risk_manager = RiskManager(
        initial_equity=10_000.0,
        config=RiskConfig(
            risk_per_trade=0.01,
            maximum_position_pct=1.0,
            minimum_position_size=0.0,
            max_concurrent_positions=3,
            daily_loss_limit_pct=0.05,
            max_drawdown_pct=0.10,
        ),
    )

    initialize_trade_journal()

    runner = PaperTradingRunner(
        execution_engine=ExecutionEngine(
            broker=broker,
            risk_manager=risk_manager,
            position_manager=PositionManager(),
        ),
        stop_policy=StopPolicy(atr_multiplier=1.5),
        defer_execution=True,
    )

    # Persist a LONG intent
    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=[CALM[0]],
        strategy=Sides("LONG"),
        timestamp=CALM[0]["timestamp"],
    )
    assert result.action == "PERSISTED_INTENT"

    # Simulate broker equity dropping to zero before execution
    # (e.g., all cash consumed by other positions, or market move)
    # Directly manipulate broker cash to 0 - this will cause
    # broker.equity() to return 0, triggering ValueError in RiskManager
    runner.execution_engine.broker.cash = 0.0

    # Execute the intent on the successor candle - should FAIL due to zero equity
    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=[CALM[0], CALM[1]],
        strategy=Sides("FLAT"),
        timestamp=CALM[1]["timestamp"],
    )

    # The runner should return INTENT_FAILED
    assert result.action == "INTENT_FAILED"

    # Intent should be FAILED, not EXECUTING
    stuck = intent_manager.load_pending_intents(status="EXECUTING")
    assert len(stuck) == 0, "no intent should remain EXECUTING"

    failed = intent_manager.load_pending_intents(status="FAILED")
    assert len(failed) == 1
    assert failed[0].status == "FAILED"
    # The failure reason should indicate the open position failed due to equity validation
    assert "open position failed" in failed[0].reason.lower()
    assert "equity" in failed[0].reason.lower()

    # No position should have been created
    assert get_position(runner) is None
    # Broker cash should remain at 0 (no order executed)
    assert broker.cash == 0.0
    # No broker orders should have been placed
    from app.database.models import load_broker_orders
    assert load_broker_orders() == []


def test_parity_entry_bar_stop_matches_backtest():
    bars = [
        bar(0, 100.0, 100.0, 100.0, 100.0),
        bar(1, 100.0, 101.0, 95.0, 99.0),    # breaches 97 on the entry bar
        bar(2, 99.0, 99.0, 99.0, 99.0),
    ]

    backtest_trades = run_backtest(bars)
    paper_rows = run_paper(bars)

    assert len(backtest_trades) == 1
    assert len(paper_rows) == 1

    assert pd.Timestamp(backtest_trades[0].entry_time) == pd.Timestamp(at(1))
    assert pd.Timestamp(backtest_trades[0].exit_time) == pd.Timestamp(at(1))

    assert_same_trade(backtest_trades[0], paper_rows[0])
