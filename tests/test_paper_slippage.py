"""
Unit and regression tests for PaperBroker slippage_bps modeling and settings.
"""

from datetime import datetime, timezone

import pytest

from app.config.settings import parse_paper_slippage_bps
from app.database.models import initialize_paper_broker_database
from app.trading.broker import PaperBroker


T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_slippage_atlas.db"
    monkeypatch.setattr("app.database.connection.DATABASE_PATH", db_file, raising=False)
    monkeypatch.setattr("app.database.connection.DB_PATH", db_file, raising=False)
    monkeypatch.setattr("app.database.models.DB_PATH", db_file, raising=False)
    initialize_paper_broker_database()


def test_zero_slippage_preserves_exact_legacy_execution():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001, slippage_bps=0.0)
    res = broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=1.0,
        price=1000.0,
        timestamp=T0,
        order_id="zero-slip-1",
    )
    assert res.success is True
    assert res.execution_price == 1000.0
    assert res.fee == pytest.approx(1.0)
    assert broker.cash == pytest.approx(8999.0)


def test_buy_slippage_increases_execution_price_fee_and_cash_deduction():
    # 50 bps = 0.5% -> BUY at 1000.0 executes at 1005.0
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001, slippage_bps=50.0)
    res = broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=2.0,
        price=1000.0,
        timestamp=T0,
        order_id="buy-slip-1",
    )
    assert res.success is True
    assert res.execution_price == pytest.approx(1005.0)
    assert res.fee == pytest.approx(2.01)
    assert broker.cash == pytest.approx(10_000.0 - 2010.0 - 2.01)


def test_sell_slippage_decreases_execution_price_and_proceeds():
    # 50 bps = 0.5% -> SELL at 1000.0 executes at 995.0
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001, slippage_bps=50.0)
    res = broker.execute_market_order(
        symbol="BTCUSDT",
        side="SELL",
        quantity=2.0,
        price=1000.0,
        timestamp=T0,
        order_id="sell-slip-1",
    )
    assert res.success is True
    assert res.execution_price == pytest.approx(995.0)
    assert res.fee == pytest.approx(1.99)
    assert broker.cash == pytest.approx(10_000.0 + 1990.0 - 1.99)


def test_buy_rejected_when_slippage_pushes_total_cost_above_cash():
    # Without slippage: 1000 + 1 = 1001 <= 1002 (would pass).
    # With 50 bps slippage: 1005 + 1.005 = 1006.005 > 1002 (must reject).
    broker = PaperBroker(initial_cash=1002.0, fee_rate=0.001, slippage_bps=50.0)
    res = broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=1.0,
        price=1000.0,
        timestamp=T0,
        order_id="buy-cap-1",
    )
    assert res.success is False
    assert "insufficient" in res.reason
    assert broker.cash == pytest.approx(1002.0)


def test_idempotent_replay_preserves_slipped_execution_price():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001, slippage_bps=25.0)
    first = broker.execute_market_order(
        symbol="ETHUSDT",
        side="BUY",
        quantity=1.0,
        price=2000.0,
        timestamp=T0,
        order_id="replay-slip-1",
    )
    second = broker.execute_market_order(
        symbol="ETHUSDT",
        side="BUY",
        quantity=1.0,
        price=2000.0,
        timestamp=T0,
        order_id="replay-slip-1",
    )
    assert second.replayed is True
    assert second.execution_price == pytest.approx(first.execution_price)
    assert second.execution_price == pytest.approx(2005.0)
    assert second.fee == pytest.approx(first.fee)


def test_save_state_failure_rolls_back_exact_slipped_cash(monkeypatch):
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001, slippage_bps=100.0)

    def boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(broker, "save_state", boom)

    with pytest.raises(RuntimeError, match="disk full"):
        broker.execute_market_order(
            symbol="BTCUSDT",
            side="BUY",
            quantity=1.0,
            price=1000.0,
            timestamp=T0,
            order_id="rollback-slip-1",
        )

    assert broker.cash == pytest.approx(10_000.0)
    assert broker.positions == {}


@pytest.mark.parametrize("bad", [-1.0, 10_000.0, 15_000.0, float("nan"), float("inf")])
def test_invalid_slippage_bps_rejected_fail_closed(bad):
    with pytest.raises(ValueError):
        PaperBroker(initial_cash=10_000.0, slippage_bps=bad)
    with pytest.raises(ValueError):
        parse_paper_slippage_bps(bad)
