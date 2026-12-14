"""
Regression tests for Phase 3 P1 fee-aware BUY position sizing and slippage alignment.
"""

from datetime import datetime, timezone

import pytest

from app.database.models import initialize_paper_broker_database
from app.risk.manager import RiskManager
from app.risk.models import RiskConfig
from app.risk.sizing import calculate_position_size
from app.trading.broker import PaperBroker
from app.trading.execution import ExecutionEngine
from app.trading.position_manager import PositionManager


T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_fee_sizing_atlas.db"
    monkeypatch.setattr("app.database.connection.DATABASE_PATH", db_file, raising=False)
    monkeypatch.setattr("app.database.connection.DB_PATH", db_file, raising=False)
    monkeypatch.setattr("app.database.models.DB_PATH", db_file, raising=False)
    monkeypatch.setattr("app.trading.journal.DB_PATH", db_file, raising=False)
    import sqlite3
    import app.database.models as db_models
    for fn_name in ("initialize_database", "initialize_paper_broker_database", "initialize_positions_database", "initialize_risk_state_database"):
        fn = getattr(db_models, fn_name, None)
        if callable(fn):
            fn()
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS positions (
                symbol TEXT PRIMARY KEY,
                trade_id TEXT NOT NULL,
                side TEXT NOT NULL,
                quantity REAL NOT NULL,
                entry_price REAL NOT NULL,
                entry_time TEXT NOT NULL,
                entry_fee REAL NOT NULL,
                stop_price REAL
            )
            """
        )
        conn.commit()


def test_zero_fee_and_zero_slippage_matches_legacy_sizing():
    qty_legacy, risk_legacy, notional_legacy = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=95.0,
        risk_per_trade=0.01,
        maximum_position_pct=0.5,
        minimum_position_size=0.0,
        fee_rate=0.0,
        cash_available=None,
        slippage_bps=0.0,
    )
    qty_zero_fee, risk_zero_fee, notional_zero_fee = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=95.0,
        risk_per_trade=0.01,
        maximum_position_pct=0.5,
        minimum_position_size=0.0,
        fee_rate=0.0,
        cash_available=10_000.0,
        slippage_bps=0.0,
    )
    assert qty_zero_fee == pytest.approx(qty_legacy)
    assert risk_zero_fee == pytest.approx(risk_legacy)
    assert notional_zero_fee == pytest.approx(notional_legacy)


def test_fee_aware_sizing_never_exceeds_cash_or_legacy_quantity():
    # Risk budget = 100 -> raw_qty = 100 / 5 = 20.0 (notional = 2000).
    # With cash_available = 1001.0 and fee_rate = 0.001 (0.1%):
    # Max notional + fee <= 1001.0 -> qty <= 1001 / (100 * 1.001) = 10.0.
    qty_legacy, _, _ = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=95.0,
        risk_per_trade=0.01,
        maximum_position_pct=1.0,
        fee_rate=0.0,
        cash_available=None,
    )
    qty_fee, risk_amt, _ = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=95.0,
        risk_per_trade=0.01,
        maximum_position_pct=1.0,
        fee_rate=0.001,
        cash_available=1001.0,
    )
    assert risk_amt == pytest.approx(100.0)
    assert qty_fee <= qty_legacy
    assert qty_fee == pytest.approx(10.0)
    assert (qty_fee * 100.0) * 1.001 <= 1001.0


def test_slippage_reduces_cash_capped_buy_quantity_and_succeeds_in_broker():
    # cash_available = 1006.005, fee_rate = 0.001, slippage_bps = 50 (0.5%).
    # Effective buy price = 100.0 * 1.005 = 100.5; with 0.1% fee -> 100.5 * 1.001 = 100.6005 per unit.
    # Max qty = 10.0.
    qty, _, _ = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=95.0,
        risk_per_trade=0.01,
        maximum_position_pct=1.0,
        fee_rate=0.001,
        cash_available=1006.005,
        slippage_bps=50.0,
    )
    assert qty == pytest.approx(10.0)

    broker = PaperBroker(initial_cash=1006.005, fee_rate=0.001, slippage_bps=50.0)
    rm = RiskManager(
        initial_equity=1006.005,
        config=RiskConfig(risk_per_trade=0.01, maximum_position_pct=1.0),
    )
    pm = PositionManager()
    engine = ExecutionEngine(broker=broker, risk_manager=rm, position_manager=pm)

    trade = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=T0,
        order_id="p3-p1-slip-1",
    )
    assert trade.result.success is True
    assert broker.cash >= 0.0


def test_minimum_position_size_checked_after_caps():
    # Capped quantity becomes 5.0, which is below minimum_position_size = 8.0.
    qty, risk_amt, notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=95.0,
        risk_per_trade=0.01,
        maximum_position_pct=1.0,
        minimum_position_size=8.0,
        fee_rate=0.001,
        cash_available=500.5,
    )
    assert qty == 0.0
    assert notional == 0.0
    assert risk_amt == pytest.approx(100.0)
