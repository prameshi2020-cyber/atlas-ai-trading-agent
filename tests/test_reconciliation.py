"""
Crash recovery for deferred execution.

A crash is simulated by raising a BaseException subclass: the engine's
in-process rollback only catches Exception, so a BaseException leaves the
databases exactly as a killed process would. After each simulated crash a
brand-new engine is built from the persisted state (a restart) and
reconciled.

Invariant under test: an order that may have reached the broker is never
sent again, ambiguous outcomes abort startup, and only provable
non-execution lets an EXECUTING intent return to PENDING.
"""

import pytest

from app.database.models import load_broker_orders
from app.risk.models import RiskConfig
from app.strategy.stop_policy import StopPolicy
from app.trading import intent_manager
from app.trading.bootstrap import create_paper_trading_engine
from app.trading.reconciliation import ReconciliationError, reconcile_trading_state
from app.trading.runner import PaperTradingRunner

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


class Crash(BaseException):
    """Simulated process death (not caught by `except Exception`)."""


@pytest.fixture
def crash_patch(monkeypatch):
    """
    A nested patch scope. Undoing it must NOT undo the autouse database
    isolation patches that share the outer `monkeypatch`: calling
    `monkeypatch.undo()` directly would silently point the test at the
    production database path.
    """
    with monkeypatch.context() as scoped:
        yield scoped


def restart():
    engine = create_paper_trading_engine(initial_cash=10_000.0)

    runner = PaperTradingRunner(
        execution_engine=engine,
        stop_policy=StopPolicy(atr_multiplier=1.5),
        defer_execution=True,
    )

    return runner


def reconcile(runner):
    return reconcile_trading_state(
        broker=runner.execution_engine.broker,
        position_manager=runner.execution_engine.position_manager,
    )


def statuses():
    return [i.status for i in intents()]


# ---------------------------------------------------------------------------
# Crash windows
# ---------------------------------------------------------------------------


def test_crash_before_any_broker_call_is_released_and_still_executes_once(
    crash_patch,
):
    runner = make_runner()
    step(runner, Sides("LONG"), 0)

    def die(**kwargs):
        raise Crash()

    crash_patch.setattr(runner.execution_engine.broker, "execute_market_order", die)

    with pytest.raises(Crash):
        step(runner, Sides("FLAT"), 1)

    assert statuses() == ["EXECUTING"]
    assert load_broker_orders() == []

    crash_patch.undo()
    restarted = restart()

    report = reconcile(restarted)

    assert [(a.outcome) for a in report.actions] == ["RELEASED"]
    assert statuses() == ["PENDING"]
    assert "no broker ledger entry" in intents()[0].reason

    # The execution candle is still the newest: the intent runs exactly once.
    result = step(restarted, Sides("FLAT"), 1)

    assert result.action == "INTENT_EXECUTED"
    assert order_ids() == [f"{intents()[0].intent_id}:open"]
    assert get_position(restarted).entry_price == 100.0


def test_released_intent_that_went_stale_during_downtime_expires_not_executes(
    crash_patch,
):
    runner = make_runner()
    step(runner, Sides("LONG"), 0)

    def die(**kwargs):
        raise Crash()

    crash_patch.setattr(runner.execution_engine.broker, "execute_market_order", die)

    with pytest.raises(Crash):
        step(runner, Sides("FLAT"), 1)

    crash_patch.undo()
    restarted = restart()
    reconcile(restarted)

    # The process was down for several candles.
    result = step(restarted, Sides("FLAT"), 3)

    assert statuses() == ["EXPIRED"]
    assert get_position(restarted) is None
    assert load_broker_orders() == []
    assert result.action == "HOLD"


def test_crash_after_broker_commit_before_position_record_aborts_startup(
    crash_patch,
):
    runner = make_runner()
    step(runner, Sides("LONG"), 0)

    def die(**kwargs):
        raise Crash()

    crash_patch.setattr(runner.execution_engine.position_manager, "open_position", die)

    with pytest.raises(Crash):
        step(runner, Sides("FLAT"), 1)

    intent_id = intents()[0].intent_id

    assert statuses() == ["EXECUTING"]
    assert order_ids() == [f"{intent_id}:open"]

    crash_patch.undo()
    restarted = restart()

    cash = restarted.execution_engine.broker.cash
    orders_before = load_broker_orders()

    with pytest.raises(ReconciliationError) as excinfo:
        reconcile(restarted)

    assert intent_id in str(excinfo.value)
    assert "ambiguous" in str(excinfo.value)

    # Nothing was changed, nothing was retried.
    assert statuses() == ["EXECUTING"]
    assert load_broker_orders() == orders_before
    assert restarted.execution_engine.broker.cash == cash

    blocked = step(restarted, Sides("LONG"), 2)

    assert blocked.action == "REJECT"
    assert "EXECUTING" in blocked.reason
    assert load_broker_orders() == orders_before


def test_crash_after_position_saved_before_status_update_is_marked_executed(
    crash_patch,
):
    runner = make_runner()
    step(runner, Sides("LONG"), 0)

    real_update = intent_manager.update_status

    def die_on_executed(**kwargs):
        if kwargs["status"] == "EXECUTED":
            raise Crash()

        return real_update(**kwargs)

    crash_patch.setattr(intent_manager, "update_status", die_on_executed)

    with pytest.raises(Crash):
        step(runner, Sides("FLAT"), 1)

    intent_id = intents()[0].intent_id

    assert statuses() == ["EXECUTING"]
    assert order_ids() == [f"{intent_id}:open"]
    assert get_position(runner).trade_id == intent_id

    crash_patch.undo()
    restarted = restart()

    cash = restarted.execution_engine.broker.cash

    report = reconcile(restarted)

    assert [a.outcome for a in report.actions] == ["EXECUTED"]

    stored = intents()[0]

    assert stored.status == "EXECUTED"
    assert stored.trade_id == intent_id
    assert stored.executed_at == at(1)

    # No duplicate execution, and replaying the batch changes nothing.
    again = step(restarted, Sides("LONG"), 1)

    assert again.action == "HOLD"
    assert order_ids() == [f"{intent_id}:open"]
    assert restarted.execution_engine.broker.cash == cash
    assert get_position(restarted).trade_id == intent_id


def test_executed_trade_does_not_execute_again_after_restart():
    runner = make_runner()
    strategy = Sides("LONG")

    step(runner, strategy, 0)
    step(runner, strategy, 1)

    ledger = load_broker_orders()
    intent_id = intents()[0].intent_id

    restarted = restart()

    assert reconcile(restarted).changed is False

    for upto in (1, 2, 3):
        result = step(restarted, Sides("LONG"), upto)

        assert result.action == "HOLD"

    assert load_broker_orders() == ledger
    assert statuses() == ["EXECUTED"]
    assert get_position(restarted).trade_id == intent_id


# ---------------------------------------------------------------------------
# Reversal crash windows
# ---------------------------------------------------------------------------


def test_crash_after_reversal_close_before_open_keeps_the_close_and_fails_the_intent(
    crash_patch,
):
    runner = make_runner()
    strategy = Sides("LONG", "SHORT", "FLAT")

    step(runner, strategy, 0)
    step(runner, strategy, 1)  # LONG executed, SHORT intent persisted

    first, second = intents()

    real_open = runner.execution_engine.open_position

    def die_on_reversal_open(**kwargs):
        if kwargs.get("order_id") == f"{second.intent_id}:open":
            raise Crash()

        return real_open(**kwargs)

    crash_patch.setattr(
        runner.execution_engine, "open_position", die_on_reversal_open
    )

    with pytest.raises(Crash):
        step(runner, strategy, 2)

    assert order_ids() == [
        f"{first.intent_id}:open",
        f"{second.intent_id}:close",
    ]
    assert len(journal_rows()) == 1

    crash_patch.undo()
    restarted = restart()

    report = reconcile(restarted)

    assert [a.outcome for a in report.actions] == ["FAILED"]

    stored = intents()[1]

    assert stored.status == "FAILED"
    assert stored.closed_trade_id == first.intent_id
    assert "open leg never executed" in stored.reason
    assert get_position(restarted) is None

    # The open leg is never retried on a later candle.
    step(restarted, Sides("FLAT"), 3)

    assert order_ids() == [
        f"{first.intent_id}:open",
        f"{second.intent_id}:close",
    ]


def test_crash_after_reversal_close_at_the_broker_but_before_position_update_aborts(
    crash_patch,
):
    runner = make_runner()
    strategy = Sides("LONG", "SHORT", "FLAT")

    step(runner, strategy, 0)
    step(runner, strategy, 1)

    second = intents()[1]

    def die(**kwargs):
        raise Crash()

    crash_patch.setattr(runner.execution_engine.position_manager, "close_position", die)

    with pytest.raises(Crash):
        step(runner, strategy, 2)

    assert f"{second.intent_id}:close" in order_ids()
    assert journal_rows() == []

    crash_patch.undo()
    restarted = restart()

    with pytest.raises(ReconciliationError) as excinfo:
        reconcile(restarted)

    assert second.intent_id in str(excinfo.value) or "disagree" in str(excinfo.value)
    assert statuses()[1] == "EXECUTING"


def test_completed_reversal_interrupted_before_status_update_is_marked_executed(
    crash_patch,
):
    runner = make_runner()
    strategy = Sides("LONG", "SHORT", "FLAT")

    step(runner, strategy, 0)
    step(runner, strategy, 1)

    first, second = intents()

    real_update = intent_manager.update_status

    def die_on_executed(**kwargs):
        if kwargs["status"] == "EXECUTED" and kwargs["intent_id"] == second.intent_id:
            raise Crash()

        return real_update(**kwargs)

    crash_patch.setattr(intent_manager, "update_status", die_on_executed)

    with pytest.raises(Crash):
        step(runner, strategy, 2)

    crash_patch.undo()
    restarted = restart()

    report = reconcile(restarted)

    assert [a.outcome for a in report.actions] == ["EXECUTED"]

    stored = intents()[1]

    assert stored.status == "EXECUTED"
    assert stored.trade_id == second.intent_id
    assert stored.closed_trade_id == first.intent_id
    assert get_position(restarted).side == "SHORT"
    assert len(order_ids()) == 3


# ---------------------------------------------------------------------------
# Other reconciliation rules
# ---------------------------------------------------------------------------


def test_a_reversed_order_id_cannot_be_reused_so_the_intent_fails():
    runner = make_runner()
    step(runner, Sides("LONG"), 0)

    intent = intents()[0]

    assert intent_manager.claim_for_execution(intent.intent_id)

    result = runner.execution_engine.broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=5.0,
        price=100.0,
        timestamp=at(1),
        order_id=f"{intent.intent_id}:open",
    )
    runner.execution_engine.broker.reverse_execution(result)

    restarted = restart()
    report = reconcile(restarted)

    assert [a.outcome for a in report.actions] == ["FAILED"]
    assert statuses() == ["FAILED"]
    assert "reversed" in intents()[0].reason


def test_reconciliation_is_idempotent():
    runner = make_runner()
    step(runner, Sides("LONG"), 0)

    intent = intents()[0]
    intent_manager.claim_for_execution(intent.intent_id)

    restarted = restart()

    first = reconcile(restarted)
    second = reconcile(restarted)

    assert first.changed is True
    assert second.changed is False
    assert statuses() == ["PENDING"]


def test_consistent_state_reconciles_with_no_actions():
    runner = make_runner()
    strategy = Sides("LONG")

    step(runner, strategy, 0)
    step(runner, strategy, 1)

    restarted = restart()

    assert reconcile(restarted).actions == []


def test_broker_holding_without_a_position_record_aborts():
    runner = make_runner()

    runner.execution_engine.broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=3.0,
        price=100.0,
        timestamp=at(0),
    )

    restarted = restart()

    with pytest.raises(ReconciliationError, match="no position record"):
        reconcile(restarted)


def test_position_record_without_a_broker_holding_aborts():
    runner = make_runner()
    strategy = Sides("LONG")

    step(runner, strategy, 0)
    step(runner, strategy, 1)

    broker = runner.execution_engine.broker
    broker.positions.clear()
    broker.save_state()

    restarted = restart()

    with pytest.raises(ReconciliationError, match="broker holds nothing"):
        reconcile(restarted)


def test_quantity_mismatch_between_broker_and_position_record_aborts():
    runner = make_runner()
    strategy = Sides("LONG")

    step(runner, strategy, 0)
    step(runner, strategy, 1)

    broker = runner.execution_engine.broker
    broker.positions["BTCUSDT"] = broker.positions["BTCUSDT"] * 2
    broker.save_state()

    restarted = restart()

    with pytest.raises(ReconciliationError, match="implies"):
        reconcile(restarted)
