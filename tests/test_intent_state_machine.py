"""
Strict intent lifecycle, compare-and-set transitions, database-enforced
uniqueness, schema migration and concurrency.

Every test runs against the isolated per-test database created by the
autouse fixture in tests/conftest.py.
"""

import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest

from app.database import connection as connection_module
from app.database.models import (
    DuplicateIntentError,
    IntentSchemaError,
    initialize_pending_intents_database,
)
from app.trading import intent_manager
from app.trading.intent_manager import (
    ALLOWED_TRANSITIONS,
    AllowedStatus,
    IntentDataError,
    IntentTransitionConflict,
    InvalidIntentTransition,
)


BASE = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def make(minutes: int = 0, symbol: str = "BTCUSDT", side: str = "LONG"):
    return intent_manager.create_intent(
        symbol=symbol,
        side=side,
        decision_timestamp=BASE + timedelta(minutes=minutes, seconds=1),
        source_candle_timestamp=BASE + timedelta(minutes=minutes),
        atr=2.0,
        reason="test",
    )


def move(intent_id: str, *path: str) -> None:
    for status in path:
        intent_manager.update_status(intent_id=intent_id, status=status)


PATHS_TO = {
    "PENDING": (),
    "EXECUTING": ("EXECUTING",),
    "EXECUTED": ("EXECUTING", "EXECUTED"),
    "FAILED": ("EXECUTING", "FAILED"),
    "EXPIRED": ("EXPIRED",),
    "CANCELLED": ("CANCELLED",),
}


def test_allowed_transition_table_is_exactly_the_approved_state_machine():
    assert ALLOWED_TRANSITIONS == {
        "PENDING": frozenset({"EXECUTING", "EXPIRED", "CANCELLED"}),
        "EXECUTING": frozenset({"EXECUTED", "FAILED"}),
        "EXECUTED": frozenset(),
        "FAILED": frozenset(),
        "EXPIRED": frozenset(),
        "CANCELLED": frozenset(),
    }
    assert set(ALLOWED_TRANSITIONS) == set(AllowedStatus)


@pytest.mark.parametrize("source", sorted(AllowedStatus))
@pytest.mark.parametrize("target", sorted(AllowedStatus))
def test_every_status_pair_follows_the_state_machine(source, target):
    intent = make()
    move(intent.intent_id, *PATHS_TO[source])

    if target in ALLOWED_TRANSITIONS[source]:
        intent_manager.update_status(
            intent_id=intent.intent_id, status=target
        )
        assert intent_manager.get_intent(intent.intent_id).status == target
    else:
        with pytest.raises(InvalidIntentTransition):
            intent_manager.update_status(
                intent_id=intent.intent_id, status=target
            )
        assert intent_manager.get_intent(intent.intent_id).status == source


def test_transition_never_erases_existing_audit_fields():
    intent = make()
    executed_at = BASE + timedelta(minutes=1)

    intent_manager.update_status(
        intent_id=intent.intent_id, status="EXECUTING"
    )
    intent_manager.update_status(
        intent_id=intent.intent_id,
        status="EXECUTED",
        executed_at=executed_at,
        trade_id="trade-1",
        closed_trade_id="old-trade",
    )

    stored = intent_manager.get_intent(intent.intent_id)

    assert stored.status == "EXECUTED"
    assert stored.executed_at == executed_at
    assert stored.trade_id == "trade-1"
    assert stored.closed_trade_id == "old-trade"
    assert stored.executing_at is not None
    assert stored.updated_at is not None


def test_claim_for_execution_succeeds_once_then_returns_false():
    intent = make()

    assert intent_manager.claim_for_execution(intent.intent_id) is True
    assert intent_manager.claim_for_execution(intent.intent_id) is False
    assert intent_manager.get_intent(intent.intent_id).status == "EXECUTING"


def test_claim_fails_for_an_expired_intent():
    intent = make()
    move(intent.intent_id, "EXPIRED")

    assert intent_manager.claim_for_execution(intent.intent_id) is False
    assert intent_manager.get_intent(intent.intent_id).status == "EXPIRED"


def test_concurrent_claims_have_exactly_one_winner():
    intent = make()
    results: list[bool] = []
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()
        results.append(intent_manager.claim_for_execution(intent.intent_id))

    threads = [threading.Thread(target=worker) for _ in range(8)]

    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(results) == [False] * 7 + [True]
    assert intent_manager.get_intent(intent.intent_id).status == "EXECUTING"


def test_lost_compare_and_set_raises_conflict(monkeypatch):
    intent = make()

    monkeypatch.setattr(
        intent_manager,
        "db_transition_intent_status",
        lambda **kwargs: False,
    )

    with pytest.raises(IntentTransitionConflict):
        intent_manager.update_status(
            intent_id=intent.intent_id, status="EXECUTING"
        )


def test_unknown_intent_raises_not_found():
    with pytest.raises(intent_manager.IntentNotFound):
        intent_manager.update_status(intent_id="missing", status="EXECUTING")


def test_release_requires_proof_and_only_applies_to_executing():
    intent = make()

    with pytest.raises(IntentTransitionConflict):
        intent_manager.release_unexecuted_intent(
            intent_id=intent.intent_id, proof="nothing"
        )

    intent_manager.claim_for_execution(intent.intent_id)

    with pytest.raises(ValueError):
        intent_manager.release_unexecuted_intent(
            intent_id=intent.intent_id, proof="   "
        )

    assert intent_manager.get_intent(intent.intent_id).status == "EXECUTING"

    intent_manager.release_unexecuted_intent(
        intent_id=intent.intent_id,
        proof="no broker ledger entry for either order id",
    )

    released = intent_manager.get_intent(intent.intent_id)

    assert released.status == "PENDING"
    assert "no broker ledger entry" in released.reason


def test_generic_update_cannot_return_executing_to_pending():
    intent = make()
    move(intent.intent_id, "EXECUTING")

    with pytest.raises(InvalidIntentTransition):
        intent_manager.update_status(
            intent_id=intent.intent_id, status="PENDING"
        )


def test_naive_timestamps_are_rejected_at_the_intent_boundary():
    naive = datetime(2026, 1, 1, 12, 0)

    with pytest.raises(IntentDataError):
        intent_manager.create_intent(
            symbol="BTCUSDT",
            side="LONG",
            decision_timestamp=BASE,
            source_candle_timestamp=naive,
            atr=1.0,
        )

    with pytest.raises(IntentDataError):
        intent_manager.create_intent(
            symbol="BTCUSDT",
            side="LONG",
            decision_timestamp=naive,
            source_candle_timestamp=BASE,
            atr=1.0,
        )

    assert intent_manager.load_pending_intents() == []


def test_uniqueness_holds_across_equivalent_utc_offsets():
    plus_two = timezone(timedelta(hours=2))

    make()

    with pytest.raises(DuplicateIntentError):
        intent_manager.create_intent(
            symbol="BTCUSDT",
            side="SHORT",
            decision_timestamp=BASE,
            source_candle_timestamp=BASE.astimezone(plus_two),
            atr=1.0,
        )

    stored = intent_manager.load_pending_intents()

    assert len(stored) == 1
    assert stored[0].source_candle_timestamp == BASE
    assert stored[0].source_candle_timestamp.utcoffset() == timedelta(0)


def test_same_candle_different_symbols_are_independent():
    make(symbol="BTCUSDT")
    make(symbol="ETHUSDT")

    assert len(intent_manager.load_pending_intents()) == 2


def test_intents_load_in_chronological_order_of_source_candle():
    late = make(minutes=5)
    early = make(minutes=1)
    middle = make(minutes=3)

    ordered = [i.intent_id for i in intent_manager.load_pending_intents()]

    assert ordered == [early.intent_id, middle.intent_id, late.intent_id]


def test_creation_timestamp_is_timezone_aware_utc():
    intent = make()

    assert intent.created_at.utcoffset() == timedelta(0)


# --- startup / schema ---------------------------------------------------------


def _use_fresh_empty_database(monkeypatch, tmp_path):
    path = tmp_path / "fresh_empty.db"
    monkeypatch.setattr(connection_module, "DATABASE_PATH", path)
    monkeypatch.setattr(connection_module, "DATA_DIR", tmp_path)
    return path


def test_loading_intents_works_on_a_database_with_no_intent_table(
    monkeypatch, tmp_path
):
    """
    Regression for audit finding #2: the first pending-intent lookup used to
    hit a SELECT on a table that only create_intent() ever created.
    """
    path = _use_fresh_empty_database(monkeypatch, tmp_path)

    raw = sqlite3.connect(path)
    tables = raw.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()
    raw.close()

    assert tables == []

    assert intent_manager.load_pending_intents(status="PENDING") == []


def test_migration_adds_columns_to_a_legacy_table_and_keeps_rows(
    monkeypatch, tmp_path
):
    path = _use_fresh_empty_database(monkeypatch, tmp_path)

    raw = sqlite3.connect(path)
    raw.execute(
        """
        CREATE TABLE pending_intents (
            intent_id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            decision_timestamp TEXT NOT NULL,
            source_candle_timestamp TEXT NOT NULL,
            status TEXT NOT NULL,
            atr REAL,
            created_at TEXT NOT NULL,
            executed_at TEXT,
            trade_id TEXT,
            reason TEXT
        )
        """
    )
    raw.execute(
        "INSERT INTO pending_intents VALUES "
        "('legacy','BTCUSDT','LONG',?,?,'PENDING',1.5,?,NULL,NULL,NULL)",
        (
            BASE.isoformat(),
            BASE.isoformat(),
            BASE.isoformat(),
        ),
    )
    raw.commit()
    raw.close()

    initialize_pending_intents_database()

    raw = sqlite3.connect(path)
    columns = {
        row[1] for row in raw.execute("PRAGMA table_info(pending_intents)")
    }
    indexes = {
        row[1] for row in raw.execute("PRAGMA index_list(pending_intents)")
    }
    raw.close()

    assert {"updated_at", "executing_at", "closed_trade_id"} <= columns
    assert "idx_pending_intents_symbol_source" in indexes

    loaded = intent_manager.load_pending_intents()

    assert [i.intent_id for i in loaded] == ["legacy"]
    assert loaded[0].status == "PENDING"


def test_migration_refuses_legacy_duplicates_and_deletes_nothing(
    monkeypatch, tmp_path
):
    path = _use_fresh_empty_database(monkeypatch, tmp_path)

    raw = sqlite3.connect(path)
    raw.execute(
        """
        CREATE TABLE pending_intents (
            intent_id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            decision_timestamp TEXT NOT NULL,
            source_candle_timestamp TEXT NOT NULL,
            status TEXT NOT NULL,
            atr REAL,
            created_at TEXT NOT NULL,
            executed_at TEXT,
            trade_id TEXT,
            reason TEXT
        )
        """
    )
    for intent_id in ("a", "b"):
        raw.execute(
            "INSERT INTO pending_intents VALUES "
            "(?,'BTCUSDT','LONG',?,?,'PENDING',1.5,?,NULL,NULL,NULL)",
            (
                intent_id,
                BASE.isoformat(),
                BASE.isoformat(),
                BASE.isoformat(),
            ),
        )
    raw.commit()
    raw.close()

    with pytest.raises(IntentSchemaError, match="BTCUSDT"):
        initialize_pending_intents_database()

    raw = sqlite3.connect(path)
    count = raw.execute("SELECT COUNT(*) FROM pending_intents").fetchone()[0]
    raw.close()

    assert count == 2
