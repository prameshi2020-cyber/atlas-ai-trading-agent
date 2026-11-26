"""
Idempotent order identity in the paper broker and the execution engine.

The broker records each identified order in a ledger row written in the
SAME transaction as the cash/position update. A ledger row therefore proves
the broker applied the order, which is what lets crash recovery decide
whether an order ran without ever blindly re-sending it.
"""

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from app.database import connection as connection_module
from app.database.models import load_broker_order, load_broker_orders
from app.risk.manager import RiskManager
from app.risk.models import RiskConfig
from app.trading.broker import PaperBroker
from app.trading.execution import REPLAY_REASON, ExecutionEngine
from app.trading.journal import initialize_trade_journal
from app.trading.position_manager import PositionManager


TS = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def make_broker(cash: float = 10_000.0) -> PaperBroker:
    return PaperBroker(initial_cash=cash, fee_rate=0.001)


def make_engine(cash: float = 10_000.0) -> ExecutionEngine:
    return ExecutionEngine(
        broker=make_broker(cash),
        risk_manager=RiskManager(
            initial_equity=cash,
            config=RiskConfig(
                risk_per_trade=0.01,
                maximum_position_pct=1.0,
                max_concurrent_positions=3,
                daily_loss_limit_pct=0.05,
                max_drawdown_pct=0.10,
            ),
        ),
        position_manager=PositionManager(),
    )


def buy(broker, order_id, quantity=10.0, price=100.0):
    return broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=quantity,
        price=price,
        timestamp=TS,
        order_id=order_id,
    )


def test_identified_order_writes_exactly_one_ledger_row():
    broker = make_broker()

    result = buy(broker, "intent-1:open")

    assert result.success and not result.replayed
    assert result.order_id == "intent-1:open"

    rows = load_broker_orders()

    assert len(rows) == 1
    assert rows[0]["order_id"] == "intent-1:open"
    assert rows[0]["symbol"] == "BTCUSDT"
    assert rows[0]["side"] == "BUY"
    assert rows[0]["quantity"] == pytest.approx(10.0)
    assert rows[0]["price"] == pytest.approx(100.0)
    assert rows[0]["fee"] == pytest.approx(1.0)
    assert rows[0]["status"] == "FILLED"
    assert datetime.fromisoformat(rows[0]["timestamp"]) == TS


def test_anonymous_orders_are_not_ledgered_and_behave_as_before():
    broker = make_broker()

    result = broker.execute_market_order(
        symbol="BTCUSDT", side="BUY", quantity=1.0, price=100.0, timestamp=TS
    )

    assert result.success and result.order_id is None
    assert load_broker_orders() == []


def test_resubmitting_the_same_order_id_applies_nothing_twice():
    broker = make_broker()

    first = buy(broker, "dup")
    cash_after_first = broker.cash
    positions_after_first = dict(broker.positions)

    second = buy(broker, "dup")

    assert first.replayed is False
    assert second.replayed is True
    assert second.success is True
    assert second.quantity == first.quantity
    assert second.execution_price == first.execution_price
    assert second.fee == first.fee
    assert broker.cash == cash_after_first
    assert broker.positions == positions_after_first
    assert len(load_broker_orders()) == 1


def test_replay_ignores_changed_parameters_and_returns_recorded_outcome():
    broker = make_broker()

    first = buy(broker, "dup", quantity=10.0, price=100.0)
    second = buy(broker, "dup", quantity=999.0, price=1.0)

    assert second.replayed is True
    assert second.quantity == first.quantity
    assert second.execution_price == first.execution_price
    assert broker.positions == {"BTCUSDT": 10.0}


def test_replay_is_recognised_after_a_restart():
    broker = make_broker()
    buy(broker, "survives")

    restarted = make_broker()
    assert restarted.load_state() is True

    cash, positions = restarted.cash, dict(restarted.positions)

    again = buy(restarted, "survives")

    assert again.replayed is True
    assert restarted.cash == cash
    assert restarted.positions == positions


def test_failed_orders_leave_no_ledger_row_and_do_not_consume_the_id():
    broker = make_broker(cash=100.0)

    rejected = buy(broker, "too-big", quantity=1_000.0)

    assert rejected.success is False
    assert load_broker_order("too-big") is None

    accepted = buy(broker, "too-big", quantity=0.1)

    assert accepted.success is True and accepted.replayed is False


def test_ledger_and_state_commit_atomically(monkeypatch):
    """
    Simulate a lost race: the ledger already holds the id but the replay
    check misses it. The ledger INSERT then fails and, because cash,
    positions and the ledger share one transaction, NOTHING is persisted
    and the in-memory change is undone.
    """
    broker = make_broker()
    buy(broker, "taken")

    persisted_before = broker_state_on_disk()
    cash_before, positions_before = broker.cash, dict(broker.positions)

    monkeypatch.setattr("app.trading.broker.load_broker_order", lambda _id: None)

    with pytest.raises(sqlite3.IntegrityError):
        buy(broker, "taken", quantity=5.0)

    assert broker_state_on_disk() == persisted_before
    assert broker.cash == pytest.approx(cash_before)
    assert broker.positions == positions_before


def broker_state_on_disk():
    raw = sqlite3.connect(connection_module.DATABASE_PATH)
    try:
        cash = raw.execute("SELECT cash FROM paper_account").fetchone()[0]
        positions = raw.execute(
            "SELECT symbol, quantity FROM paper_positions ORDER BY symbol"
        ).fetchall()
        orders = raw.execute(
            "SELECT order_id, status FROM broker_orders ORDER BY order_id"
        ).fetchall()
        return cash, positions, orders
    finally:
        raw.close()


def test_reversal_marks_the_ledger_and_restores_cash():
    broker = make_broker()
    start_cash = broker.cash

    result = buy(broker, "to-undo")
    broker.reverse_execution(result)

    assert broker.cash == pytest.approx(start_cash)
    assert broker.positions == {}
    assert load_broker_order("to-undo")["status"] == "REVERSED"

    again = buy(broker, "to-undo")

    assert again.replayed is True
    assert again.success is False
    assert "reversed" in again.reason
    assert broker.cash == pytest.approx(start_cash)


# --- ExecutionEngine ---------------------------------------------------------


def test_engine_open_uses_the_supplied_trade_id_and_order_id():
    engine = make_engine()

    execution = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TS,
        order_id="abc:open",
        trade_id="abc",
    )

    assert execution.result.success
    assert execution.trade_id == "abc"
    assert engine.position_manager.get_position("BTCUSDT").trade_id == "abc"
    assert load_broker_order("abc:open")["status"] == "FILLED"


def test_engine_fails_closed_when_the_order_was_already_applied():
    """
    The broker holds the order but no position exists (the crash window
    between broker commit and position save). Re-running the same order id
    must NOT open a position, journal anything or move cash again.
    """
    engine = make_engine()
    initialize_trade_journal()

    engine.broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=20.0,
        price=100.0,
        timestamp=TS,
        order_id="ghost:open",
    )

    cash_before = engine.broker.cash
    positions_before = dict(engine.broker.positions)

    execution = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TS,
        order_id="ghost:open",
        trade_id="ghost",
    )

    assert execution.result.success is False
    assert execution.result.reason == REPLAY_REASON
    assert execution.result.replayed is True
    assert engine.position_manager.has_position("BTCUSDT") is False
    assert engine.broker.cash == cash_before
    assert engine.broker.positions == positions_before
    assert len(load_broker_orders()) == 1


def test_engine_close_with_order_id_is_idempotent_and_journals_once():
    engine = make_engine()

    engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TS,
        order_id="t:open",
        trade_id="t",
    )

    closed = engine.close_position(
        symbol="BTCUSDT",
        exit_price=110.0,
        timestamp=TS + timedelta(minutes=1),
        exit_reason="manual",
        order_id="t:close",
    )

    assert closed.result.success and closed.trade_id == "t"

    cash_after = engine.broker.cash

    # The position is gone, so a second close cannot proceed even before
    # the broker is consulted; the ledger still holds exactly two orders.
    again = engine.close_position(
        symbol="BTCUSDT",
        exit_price=110.0,
        timestamp=TS + timedelta(minutes=1),
        exit_reason="manual",
        order_id="t:close",
    )

    assert again.result.success is False
    assert engine.broker.cash == cash_after
    assert sorted(r["order_id"] for r in load_broker_orders()) == [
        "t:close",
        "t:open",
    ]

    raw = sqlite3.connect(connection_module.DATABASE_PATH)
    journal_rows = raw.execute(
        "SELECT trade_id FROM trade_journal"
    ).fetchall()
    raw.close()

    assert journal_rows == [("t",)]
