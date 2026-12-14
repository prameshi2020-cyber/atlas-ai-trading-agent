"""
Stage 9: PositionManager zero/negative quantity filter alignment tests.
"""

import logging

import pytest

from app.database.connection import get_connection
from app.database.models import initialize_paper_broker_database
from app.trading.broker import PaperBroker
from app.trading.position_manager import PositionManager


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_stage9_atlas.db"
    monkeypatch.setattr("app.database.connection.DB_PATH", db_file, raising=False)
    monkeypatch.setattr("app.database.models.DB_PATH", db_file, raising=False)
    initialize_paper_broker_database()


def _insert_position(symbol: str, quantity: float, trade_id: str) -> None:
    conn = get_connection()
    try:
        conn.execute(
            """
            INSERT INTO positions (
                symbol, trade_id, side, quantity, entry_price,
                entry_time, entry_fee, stop_price
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                symbol,
                trade_id,
                "LONG",
                quantity,
                100.0,
                "2026-01-01T12:00:00+00:00",
                0.1,
                95.0,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def test_load_positions_skips_zero_qty_with_warning_and_loads_valid_rows(caplog):
    _insert_position("BTCUSDT", 0.0, "zero-qty-1")
    _insert_position("ETHUSDT", 2.5, "valid-pos-1")

    pm = PositionManager()
    with caplog.at_level(logging.WARNING):
        pm.load_positions()

    assert pm.get_position("BTCUSDT") is None
    eth = pm.get_position("ETHUSDT")
    assert eth is not None
    assert eth.quantity == pytest.approx(2.5)
    assert any(
        "Skipping persisted position with non-positive quantity for BTCUSDT" in r.message
        for r in caplog.records
    )


def test_load_positions_skips_negative_qty_with_warning(caplog):
    _insert_position("SOLUSDT", -1.0, "neg-qty-1")
    _insert_position("ETHUSDT", 1.5, "valid-pos-2")

    pm = PositionManager()
    with caplog.at_level(logging.WARNING):
        pm.load_positions()

    assert pm.get_position("SOLUSDT") is None
    assert pm.get_position("ETHUSDT") is not None
    assert any(
        "Skipping persisted position with non-positive quantity for SOLUSDT" in r.message
        for r in caplog.records
    )


def test_broker_load_state_remains_strict_on_zero_qty(monkeypatch):
    broker = PaperBroker(initial_cash=1_000.0, fee_rate=0.001)
    monkeypatch.setattr(
        "app.trading.broker.load_paper_broker_state",
        lambda: (1_000.0, {"BTCUSDT": 0.0}),
    )

    with pytest.raises(ValueError):
        broker.load_state()
