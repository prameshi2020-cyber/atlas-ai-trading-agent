"""
Stage 3: Broker reverse_execution in-memory rollback on persistence failure.
"""

from datetime import datetime, timezone

import pytest

from app.database.models import load_broker_orders
from app.trading.broker import PaperBroker


TS = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_stage3_atlas.db"
    monkeypatch.setattr("app.database.connection.DB_PATH", db_file, raising=False)
    monkeypatch.setattr("app.database.models.DB_PATH", db_file, raising=False)


def test_reverse_execution_buy_rolls_back_in_memory_on_save_failure(monkeypatch):
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    buy_result = broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=2.0,
        price=100.0,
        timestamp=TS,
        order_id="ord-buy-1",
    )
    assert buy_result.success is True

    cash_before_reverse = broker.cash
    positions_before_reverse = dict(broker.positions)

    def failing_save_state(**kwargs):
        raise RuntimeError("disk write failed")

    monkeypatch.setattr(broker, "save_state", failing_save_state)

    with pytest.raises(RuntimeError, match="disk write failed"):
        broker.reverse_execution(buy_result)

    assert broker.cash == cash_before_reverse
    assert broker.positions == positions_before_reverse

    orders = load_broker_orders()
    assert len(orders) == 1
    assert orders[0]["order_id"] == "ord-buy-1"
    assert orders[0]["status"] == "FILLED"


def test_reverse_execution_sell_rolls_back_in_memory_on_save_failure(monkeypatch):
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    sell_result = broker.execute_market_order(
        symbol="BTCUSDT",
        side="SELL",
        quantity=1.5,
        price=100.0,
        timestamp=TS,
        order_id="ord-sell-1",
    )
    assert sell_result.success is True

    cash_before_reverse = broker.cash
    positions_before_reverse = dict(broker.positions)

    def failing_save_state(**kwargs):
        raise RuntimeError("sqlite locked")

    monkeypatch.setattr(broker, "save_state", failing_save_state)

    with pytest.raises(RuntimeError, match="sqlite locked"):
        broker.reverse_execution(sell_result)

    assert broker.cash == cash_before_reverse
    assert broker.positions == positions_before_reverse

    orders = load_broker_orders()
    assert len(orders) == 1
    assert orders[0]["order_id"] == "ord-sell-1"
    assert orders[0]["status"] == "FILLED"


def test_reverse_execution_succeeds_and_marks_ledger_reversed():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    buy_result = broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=2.0,
        price=100.0,
        timestamp=TS,
        order_id="ord-buy-ok",
    )
    assert buy_result.success is True

    broker.reverse_execution(buy_result)

    assert broker.cash == pytest.approx(10_000.0)
    assert broker.positions == {}

    orders = load_broker_orders()
    assert len(orders) == 1
    assert orders[0]["order_id"] == "ord-buy-ok"
    assert orders[0]["status"] == "REVERSED"
