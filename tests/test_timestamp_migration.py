"""
Stage 8: Startup timestamp compatibility & one-time migration tests.
"""

from datetime import datetime, timezone
import logging

import pytest

from app.database.connection import get_connection
from app.database.models import initialize_paper_broker_database
from app.trading import intent_manager
from app.trading.position_manager import PositionManager


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_stage8_atlas.db"
    monkeypatch.setattr("app.database.connection.DB_PATH", db_file, raising=False)
    monkeypatch.setattr("app.database.models.DB_PATH", db_file, raising=False)
    initialize_paper_broker_database()
    intent_manager.initialize_intent_db()


def test_naive_persisted_intent_is_migrated_once_and_idempotent(caplog):
    conn = get_connection()
    try:
        conn.execute(
            """
            INSERT INTO pending_intents (
                intent_id, symbol, side, decision_timestamp,
                source_candle_timestamp, status, atr, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "legacy-intent-1",
                "BTCUSDT",
                "LONG",
                "2026-01-01T12:00:00",
                "2026-01-01T12:00:00",
                "PENDING",
                1.5,
                "2026-01-01T12:00:00+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    with caplog.at_level(logging.WARNING):
        intents = intent_manager.load_pending_intents(status="PENDING")

    assert len(intents) == 1
    assert intents[0].decision_timestamp == datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    assert intents[0].source_candle_timestamp == datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    assert any("Migrating naive persisted intent timestamp" in r.message for r in caplog.records)

    # Verify DB row was rewritten with UTC offset
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT decision_timestamp, source_candle_timestamp FROM pending_intents WHERE intent_id = ?",
            ("legacy-intent-1",),
        ).fetchone()
        assert row["decision_timestamp"].endswith("+00:00")
        assert row["source_candle_timestamp"].endswith("+00:00")
    finally:
        conn.close()

    # Idempotency: second load emits no migration warnings
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        intents2 = intent_manager.load_pending_intents(status="PENDING")
    assert len(intents2) == 1
    assert not any("Migrating naive persisted intent timestamp" in r.message for r in caplog.records)


def test_naive_persisted_position_is_migrated_once_and_idempotent(caplog):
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
                "BTCUSDT",
                "legacy-pos-1",
                "LONG",
                1.0,
                100.0,
                "2026-01-01T12:00:00",
                0.1,
                95.0,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    pm = PositionManager()
    with caplog.at_level(logging.WARNING):
        pm.load_positions()

    pos = pm.get_position("BTCUSDT")
    assert pos is not None
    assert pos.entry_time == datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    assert any("Migrating naive persisted position entry_time" in r.message for r in caplog.records)

    # Verify DB row was rewritten
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT entry_time FROM positions WHERE symbol = ?",
            ("BTCUSDT",),
        ).fetchone()
        assert row["entry_time"].endswith("+00:00")
    finally:
        conn.close()

    # Idempotency: second load emits no migration warnings
    caplog.clear()
    pm2 = PositionManager()
    with caplog.at_level(logging.WARNING):
        pm2.load_positions()
    assert not any("Migrating naive persisted position entry_time" in r.message for r in caplog.records)


def test_new_intents_still_reject_naive_timestamps():
    naive = datetime(2026, 1, 1, 12, 0)
    with pytest.raises(intent_manager.IntentDataError):
        intent_manager.create_intent(
            symbol="BTCUSDT",
            side="LONG",
            decision_timestamp=naive,
            source_candle_timestamp=naive,
            atr=1.0,
        )
