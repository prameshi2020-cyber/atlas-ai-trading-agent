"""
Phase 3 P3: Zero-cash restart, rollback & execution overflow safety.

A 100%-allocated BUY (including fees) legitimately leaves the paper broker
with cash == 0.0. That state is valid and must:

  * persist cleanly and survive a restart (load_state /
    create_paper_trading_engine) instead of being rejected as invalid;
  * support mid-close rollback: when a close fails after the broker leg
    succeeded, restore_state(cash=0.0, ...) must restore the original
    zero-cash snapshot instead of raising ValueError and masking the
    original failure.

Only negative and non-finite cash is invalid. Additionally, an order whose
value (notional, fee, total cost, or post-SELL cash) overflows to inf must
fail closed BEFORE the broker mutates cash, positions or its ledger.
"""

import math
import sqlite3
from dataclasses import asdict, replace
from datetime import timedelta

import pytest

from app.database import connection as connection_module
from app.database.connection import get_connection
from app.database.models import (
    initialize_paper_broker_database,
    load_broker_orders,
    load_paper_broker_state,
    save_paper_broker_state,
    save_position,
)
from app.risk.manager import RiskManager
from app.risk.models import RiskConfig
from app.trading.bootstrap import create_paper_trading_engine
from app.trading.broker import PaperBroker
from app.trading.execution import ExecutionEngine

from app.trading.journal import initialize_trade_journal
from app.trading.models import OrderRequest
from app.trading.position_manager import PositionManager

from tests.test_broker_order_ledger import TS


def _max_affordable_buy_qty(cash: float, price: float, fee_pct: float = 0.1) -> float:
    """Largest float quantity whose notional + fee <= cash under IEEE-754 float64."""
    if cash <= 0.0 or price <= 0.0:
        return 0.0
    qty = cash / (price * (1.0 + fee_pct / 100.0))
    while qty > 0.0:
        notional = qty * price
        total_cost = notional + (notional * fee_pct / 100.0)
        if math.isfinite(total_cost) and total_cost <= cash:
            return qty
        qty = math.nextafter(qty, 0.0)
    return 0.0


def make_engine(cash: float) -> ExecutionEngine:
    # RiskManager requires day_start_equity > 0 and halts on a >=5% daily
    # loss: with cash deployed to exactly 0.0 a full close would drop
    # equity below the halt threshold before save_trade runs, so anchor
    # the risk manager's equity book at a level that survives the close.
    risk_equity = max(cash, 1_000_000.0)

    return ExecutionEngine(
        broker=PaperBroker(initial_cash=cash, fee_rate=0.001),
        risk_manager=RiskManager(
            initial_equity=risk_equity,
            config=RiskConfig(
                risk_per_trade=0.01,
                maximum_position_pct=1.0,
                max_concurrent_positions=3,
                daily_loss_limit_pct=0.05,
                max_drawdown_pct=1.0,
            ),
        ),
        position_manager=PositionManager(),
    )


# ---------------------------------------------------------------------------
# Zero-cash restart
# ---------------------------------------------------------------------------


def test_full_cash_deployment_persists_and_restarts_with_zero_cash():
    engine = make_engine(cash=10_000.0)

    opened = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=90.0,
        timestamp=TS,
        order_id="zc:open",
        trade_id="zc",
    )
    assert opened.result.success

    first_quantity = engine.broker.positions["BTCUSDT"]

    # Deploy 100% of the remaining cash (including fee) on the same
    # symbol directly through the broker so cash lands on exactly 0.0.
    remaining = engine.broker.cash
    price = 100.0
    quantity = _max_affordable_buy_qty(remaining, price, engine.broker.fee_pct)

    top_up = engine.broker.execute(
        OrderRequest(
            symbol="BTCUSDT",
            side="BUY",
            quantity=quantity,
            price=price,
            timestamp=TS,
        )
    )
    assert top_up.success
    assert engine.broker.cash == pytest.approx(0.0)

    total_quantity = first_quantity + quantity
    assert engine.broker.positions["BTCUSDT"] == pytest.approx(
        total_quantity
    )

    engine.broker.save_state()
    cash, positions = load_paper_broker_state()

    assert cash == pytest.approx(0.0)
    assert positions["BTCUSDT"] == pytest.approx(total_quantity)

    # Restart via load_state(): zero cash is valid persisted state.
    restarted_broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    assert restarted_broker.load_state() is True
    assert restarted_broker.cash == pytest.approx(0.0)
    assert restarted_broker.positions["BTCUSDT"] == pytest.approx(
        total_quantity
    )


def test_full_cash_deployment_restarts_through_bootstrap():
    engine = make_engine(cash=10_000.0)

    opened = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=90.0,
        timestamp=TS,
        order_id="zb:open",
        trade_id="zb",
    )
    assert opened.result.success

    # Spend every remaining dollar (fee included) to reach cash == 0.0.
    remaining = engine.broker.cash
    price = 100.0
    quantity = _max_affordable_buy_qty(remaining, price, engine.broker.fee_pct)

    top_up = engine.broker.execute(
        OrderRequest(
            symbol="BTCUSDT",
            side="BUY",
            quantity=quantity,
            price=price,
            timestamp=TS,
        )
    )
    assert top_up.success
    assert engine.broker.cash == pytest.approx(0.0)

    total_quantity = engine.broker.positions["BTCUSDT"]

    # Persist everything a restart needs, then rebuild the stack from disk.
    position = engine.position_manager.get_position("BTCUSDT")
    assert position is not None
    save_position(position)
    engine.risk_manager.save_state()
    engine.broker.save_state()

    restarted = create_paper_trading_engine(initial_cash=10_000.0)

    assert restarted.broker.cash == pytest.approx(0.0)
    assert restarted.broker.positions["BTCUSDT"] == pytest.approx(
        total_quantity
    )

    position = restarted.position_manager.get_position("BTCUSDT")

    assert position is not None
    # The risk-managed position quantity is what open_position sized;
    # the extra top-up lives only in the broker holding.
    assert position.quantity == pytest.approx(
        engine.broker.positions["BTCUSDT"] - quantity
    )
    assert position.trade_id == "zb"


# ---------------------------------------------------------------------------
# Zero-cash rollback (mid-close failure with original_cash == 0.0)
# ---------------------------------------------------------------------------


def journal_trade_ids():
    # Use the app connection (isolated test database) rather than a raw
    # connect to connection_module.DATABASE_PATH: after
    # monkeypatch.undo() that attribute points back at the production
    # database path.
    connection = get_connection()
    try:
        rows = connection.execute(
            "SELECT trade_id FROM trade_journal ORDER BY id"
        ).fetchall()
        return [row[0] for row in rows]
    finally:
        connection.close()


def test_mid_close_rollback_restores_zero_cash_snapshot_without_valueerror(
    monkeypatch,
):
    initialize_trade_journal()

    engine = make_engine(cash=10_000.0)

    opened = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=90.0,
        timestamp=TS,
        order_id="rb:open",
        trade_id="rb",
    )
    assert opened.result.success

    # Spend every remaining dollar (fee included) so original_cash == 0.0.
    remaining = engine.broker.cash
    price = 100.0
    quantity = _max_affordable_buy_qty(remaining, price, engine.broker.fee_pct)

    result = engine.broker.execute(
        OrderRequest(
            symbol="BTCUSDT",
            side="BUY",
            quantity=quantity,
            price=price,
            timestamp=TS,
        )
    )
    assert result.success
    assert engine.broker.cash == pytest.approx(0.0)

    # Align the PositionManager record with the broker holding: the
    # top-up above bypassed the engine, and exits refuse to run while
    # broker and PositionManager quantities disagree for the symbol.
    position = engine.position_manager.get_position("BTCUSDT")
    assert position is not None
    engine.position_manager.restore_position(
        replace(position, quantity=engine.broker.positions["BTCUSDT"])
    )

    before = {
        "cash": engine.broker.cash,
        "positions": dict(engine.broker.positions),
        "risk": asdict(engine.risk_manager.state),
    }

    def fail(*args, **kwargs):
        raise RuntimeError("journal disk full")

    monkeypatch.setattr("app.trading.execution.save_trade", fail)

    # The close fails at the journal write; the broker leg already ran,
    # so the rollback must restore the ORIGINAL zero-cash snapshot.
    with pytest.raises(RuntimeError, match="journal disk full"):
        engine.close_position(
            symbol="BTCUSDT",
            exit_price=99.0,
            timestamp=TS + timedelta(minutes=1),
            exit_reason="manual",
            order_id="rb:close",
        )

    # Capture journal state while the isolated test database is still
    # patched in (undo() would restore the production DATABASE_PATH).
    journal_ids = journal_trade_ids()

    monkeypatch.undo()

    assert engine.broker.cash == pytest.approx(before["cash"])
    assert engine.broker.positions == before["positions"]
    assert asdict(engine.risk_manager.state) == before["risk"]
    assert journal_ids == []


def test_restore_state_accepts_zero_cash_directly():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)

    broker.restore_state(cash=0.0, positions={"BTCUSDT": 2.0})

    assert broker.cash == pytest.approx(0.0)
    assert broker.positions == {"BTCUSDT": 2.0}

    cash, persisted = load_paper_broker_state()

    assert cash == pytest.approx(0.0)
    assert persisted == {"BTCUSDT": 2.0}


# ---------------------------------------------------------------------------
# Negative / non-finite cash is still rejected
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_cash",
    [-0.01, float("inf"), float("-inf")],
)
def test_load_state_rejects_negative_and_non_finite_cash(bad_cash):
    initialize_paper_broker_database()
    save_paper_broker_state(cash=bad_cash, positions={})
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)

    with pytest.raises(ValueError):
        broker.load_state()


def test_load_state_rejects_non_numeric_persisted_cash():
    # A REAL column keeps non-numeric text as TEXT; load_state must
    # reject it with a controlled ValueError, not leak a TypeError
    # from math.isfinite.
    initialize_paper_broker_database()
    connection = get_connection()

    try:
        connection.execute(
            "INSERT OR REPLACE INTO paper_account (id, cash) "
            "VALUES (1, ?)",
            ("not-a-number",),
        )
        connection.commit()
    finally:
        connection.close()

    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)

    with pytest.raises(ValueError, match="must be numeric"):
        broker.load_state()


def test_load_state_rejects_null_cash(monkeypatch):
    # The cash column is NOT NULL, so NULL cash is unreachable through
    # SQLite itself; exercise the load_state boundary directly.
    import app.trading.broker as broker_module

    monkeypatch.setattr(
        broker_module, "load_paper_broker_state", lambda: (None, {})
    )

    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)

    with pytest.raises(ValueError, match="must be numeric"):
        broker.load_state()


def test_load_state_rejects_non_numeric_persisted_quantity(monkeypatch):
    import app.trading.broker as broker_module

    monkeypatch.setattr(
        broker_module,
        "load_paper_broker_state",
        lambda: (1_000.0, {"BTCUSDT": "50.0"}),
    )

    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)

    with pytest.raises(ValueError, match="must be numeric"):
        broker.load_state()


@pytest.mark.parametrize(
    "bad_cash",
    [-0.01, float("nan"), float("inf"), float("-inf")],
)
def test_restore_state_rejects_negative_and_non_finite_cash_without_long(bad_cash):
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    broker.positions = {"BTCUSDT": -2.0}

    with pytest.raises(ValueError):
        broker.restore_state(cash=bad_cash, positions={"BTCUSDT": -2.0})

    assert broker.cash == pytest.approx(10_000.0)


def test_load_state_allows_transient_negative_cash_with_open_long():
    initialize_paper_broker_database()
    save_paper_broker_state(cash=-83.02, positions={"BTCUSDT": 0.21})

    restarted = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    assert restarted.load_state() is True
    assert restarted.cash == pytest.approx(-83.02)
    assert restarted.positions == {"BTCUSDT": pytest.approx(0.21)}


def test_load_state_rejects_negative_cash_with_short_only_positions():
    initialize_paper_broker_database()
    save_paper_broker_state(cash=-83.02, positions={"BTCUSDT": -0.21})

    restarted = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    with pytest.raises(ValueError, match="cannot be negative"):
        restarted.load_state()


def test_mid_close_rollback_allows_transient_negative_cash_with_open_long(
    monkeypatch,
):
    initialize_trade_journal()
    engine = make_engine(cash=10_000.0)

    opened = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=90.0,
        timestamp=TS,
        order_id="neg:open",
        trade_id="neg",
    )
    assert opened.result.success

    # Simulate transient negative cash after a short-cover fee while BTCUSDT LONG remains open.
    engine.broker.cash = -11.82
    engine.broker.save_state()

    def fail(*args, **kwargs):
        raise RuntimeError("journal write error")

    monkeypatch.setattr("app.trading.execution.save_trade", fail)

    with pytest.raises(RuntimeError, match="journal write error"):
        engine.close_position(
            symbol="BTCUSDT",
            exit_price=105.0,
            timestamp=TS + timedelta(minutes=1),
            exit_reason="manual",
            order_id="neg:close",
        )

    monkeypatch.undo()
    assert engine.broker.cash == pytest.approx(-11.82)
    assert engine.broker.positions["BTCUSDT"] == pytest.approx(opened.result.quantity)


class _StaticMarkProvider:
    def get_mark_quote(self, symbol: str, *, evaluation_time):
        return type("Quote", (), {"price": 100.0, "timestamp": evaluation_time})()


def test_long_plus_losing_short_cover_negative_cash_restarts_cleanly():
    initialize_trade_journal()
    engine = make_engine(cash=10_000.0)
    engine.mark_price_provider = _StaticMarkProvider()

    opened_long = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=90.0,
        timestamp=TS,
        order_id="e2e:long",
        trade_id="e2e_long",
    )
    assert opened_long.result.success

    # Deploy remaining cash into BTCUSDT LONG so cash == 0.0 while equity == 10,000.
    rem = engine.broker.cash
    top_up = engine.broker.execute(
        OrderRequest(
            symbol="BTCUSDT",
            side="BUY",
            quantity=_max_affordable_buy_qty(rem, 100.0, engine.broker.fee_pct),
            price=100.0,
            timestamp=TS,
        )
    )
    assert top_up.success
    assert engine.broker.cash == pytest.approx(0.0)

    long_pos = engine.position_manager.get_position("BTCUSDT")
    assert long_pos is not None
    engine.position_manager.restore_position(
        replace(long_pos, quantity=engine.broker.positions["BTCUSDT"])
    )

    # Open a SHORT on ETHUSDT and close it at a slight loss so broker cash becomes negative
    # while total portfolio equity remains strongly positive (~9,968).
    opened_short = engine.open_position(
        symbol="ETHUSDT",
        side="SHORT",
        entry_price=100.0,
        stop_price=105.0,
        timestamp=TS + timedelta(minutes=1),
        order_id="e2e:short:open",
        trade_id="e2e_short",
    )
    assert opened_short.result.success

    closed_short = engine.close_position(
        symbol="ETHUSDT",
        exit_price=101.0,
        timestamp=TS + timedelta(minutes=2),
        exit_reason="stop_loss",
        order_id="e2e:short:close",
    )
    assert closed_short.result.success
    assert engine.broker.cash < 0.0

    # Persist state and verify full bootstrap restart succeeds without ValueError.
    save_position(engine.position_manager.get_position("BTCUSDT"))
    engine.risk_manager.save_state()
    engine.broker.save_state()

    restarted = create_paper_trading_engine(initial_cash=10_000.0)
    assert restarted.broker.cash == pytest.approx(engine.broker.cash)
    assert restarted.broker.positions["BTCUSDT"] > 0.0


@pytest.mark.parametrize(
    "bad_cash", [True, False, "1000.0", None, [1000.0]]
)
def test_restore_state_rejects_non_numeric_cash_without_mutating(bad_cash):
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    broker.positions = {"BTCUSDT": 2.0}

    with pytest.raises(ValueError, match="must be numeric"):
        broker.restore_state(cash=bad_cash, positions={"BTCUSDT": 2.0})

    assert broker.cash == pytest.approx(10_000.0)
    assert broker.positions == {"BTCUSDT": 2.0}


@pytest.mark.parametrize("bad_quantity", [True, False, "50.0", None, [50.0]])
def test_restore_state_rejects_non_numeric_quantity_without_mutating(
    bad_quantity,
):
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    broker.positions = {"BTCUSDT": 2.0}

    with pytest.raises(ValueError, match="must be numeric"):
        broker.restore_state(
            cash=500.0, positions={"BTCUSDT": bad_quantity}
        )

    assert broker.cash == pytest.approx(10_000.0)
    assert broker.positions == {"BTCUSDT": 2.0}


def test_restore_state_accepts_int_cash_and_quantity():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)

    broker.restore_state(cash=0, positions={"BTCUSDT": 2})

    assert broker.cash == 0
    assert broker.positions == {"BTCUSDT": 2}


# ---------------------------------------------------------------------------
# Execution overflow: fail closed before any mutation
# ---------------------------------------------------------------------------


def _overflow_order(side, quantity, price):
    return OrderRequest(
        symbol="BTCUSDT",
        side=side,
        quantity=quantity,
        price=price,
        timestamp=TS,
    )


@pytest.mark.parametrize(
    "quantity,price",
    [
        (1e308, 1.8),  # notional overflows to inf
        (1e308, 1.9),  # notional overflows to inf
    ],
)
def test_buy_overflow_fails_closed_without_mutating_state(quantity, price):
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.0)

    before_cash = broker.cash
    before_positions = dict(broker.positions)

    result = broker.execute(_overflow_order("BUY", quantity, price))

    assert result.success is False
    assert result.reason == "order value must be finite"
    assert broker.cash == before_cash
    assert broker.positions == before_positions
    assert load_broker_orders() == []


def test_total_cost_overflow_fails_closed_via_fee_rate():
    # notional finite (1.9e307), fee finite, but total_cost =
    # notional + fee overflows past float max.
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    broker.fee_pct = 100.0  # fee = notional -> total_cost = 2 * notional

    before_cash = broker.cash
    before_positions = dict(broker.positions)

    result = broker.execute(_overflow_order("BUY", 1e307, 1.9))

    assert result.success is False
    assert result.reason == "order value must be finite"
    assert broker.cash == before_cash
    assert broker.positions == before_positions
    assert load_broker_orders() == []


def test_total_cost_overflow_fails_closed():
    # notional finite, fee finite, but total_cost = notional + fee overflows.
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)

    # notional 1.7e308 is finite; fee_pct=100 makes fee=notional, and
    # notional + fee overflows past float max.
    broker.fee_pct = 100.0

    before_cash = broker.cash
    before_positions = dict(broker.positions)

    result = broker.execute(_overflow_order("BUY", 1e308, 1.7))

    assert result.success is False
    assert result.reason == "order value must be finite"
    assert broker.cash == before_cash
    assert broker.positions == before_positions
    assert load_broker_orders() == []


def test_sell_overflow_fails_closed_without_mutating_state():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.0)

    # cash + (notional - fee) overflows for an enormous SELL.
    broker.cash = 1e308

    before_cash = broker.cash
    before_positions = dict(broker.positions)

    result = broker.execute(_overflow_order("SELL", 1e308, 1.7))

    assert result.success is False
    assert result.reason == "order value must be finite"
    assert broker.cash == before_cash
    assert broker.positions == before_positions
    assert load_broker_orders() == []


def test_normal_orders_still_execute_after_overflow_guard():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)

    ok = broker.execute(_overflow_order("BUY", 1.0, 100.0))

    assert ok.success is True
    assert broker.positions["BTCUSDT"] == pytest.approx(1.0)
