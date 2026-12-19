from __future__ import annotations

import logging

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List

from uuid import uuid4

from app.database.models import (
    DuplicateIntentError,
    get_intent_row,
    initialize_pending_intents_database,
    save_intent,
    load_pending_intents as db_load_pending_intents,
    update_intent_timestamps as db_update_intent_timestamps,
    transition_intent_status as db_transition_intent_status,
    delete_intent as db_delete_intent,
)


AllowedStatus = frozenset(
    {"PENDING", "EXECUTING", "EXECUTED", "EXPIRED", "CANCELLED", "FAILED"}
)

# Strict intent lifecycle:
#
#   PENDING   -> EXECUTING | EXPIRED | CANCELLED
#   EXECUTING -> EXECUTED  | FAILED
#
# EXECUTED / FAILED / EXPIRED / CANCELLED are terminal. The ONLY way back
# from EXECUTING to PENDING is release_unexecuted_intent(), which demands
# written proof that no execution happened (used by startup reconciliation).
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "PENDING": frozenset({"EXECUTING", "EXPIRED", "CANCELLED"}),
    "EXECUTING": frozenset({"EXECUTED", "FAILED"}),
    "EXECUTED": frozenset(),
    "FAILED": frozenset(),
    "EXPIRED": frozenset(),
    "CANCELLED": frozenset(),
}


class InvalidIntentTransition(ValueError):
    """The requested status change is not allowed by the state machine."""


class IntentTransitionConflict(RuntimeError):
    """Another actor changed the intent first (compare-and-set lost)."""


class IntentNotFound(LookupError):
    """No intent with the given id exists."""


logger = logging.getLogger(__name__)


class IntentDataError(ValueError):
    """A persisted or supplied intent value is unsafe to use."""


@dataclass(slots=True)
class ExecutionIntent:
    intent_id: str
    symbol: str
    side: str
    decision_timestamp: datetime
    source_candle_timestamp: datetime
    status: str
    atr: float | None
    created_at: datetime
    executed_at: datetime | None = None
    trade_id: str | None = None
    reason: str | None = None
    closed_trade_id: str | None = None
    executing_at: datetime | None = None
    updated_at: datetime | None = None


def initialize_intent_db() -> None:
    initialize_pending_intents_database()


def _require_aware_utc(value: datetime, field: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise IntentDataError(
            f"{field} must be timezone-aware (UTC); got a naive datetime"
        )

    return value.astimezone(timezone.utc)


def _parse_utc(value: str | None, field: str, intent_id: str):
    if value is None:
        return None

    parsed = datetime.fromisoformat(value)

    if parsed.tzinfo is None:
        raise IntentDataError(
            f"persisted intent {intent_id} has a naive {field}: {value!r}"
        )

    return parsed.astimezone(timezone.utc)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def create_intent(
    *,
    symbol: str,
    side: str,
    decision_timestamp: datetime,
    source_candle_timestamp: datetime,
    atr: float | None,
    reason: str | None = None,
    intent_id: str | None = None,
) -> ExecutionIntent:
    # Ensure DB table exists in the current (possibly monkeypatched) environment.
    initialize_pending_intents_database()

    if intent_id is None:
        intent_id = uuid4().hex

    status = "PENDING"

    if side not in {"LONG", "SHORT", "CLOSE"}:
        raise ValueError("side must be LONG, SHORT, or CLOSE")

    # All persisted timestamps are normalised to timezone-aware UTC so the
    # (symbol, source_candle_timestamp) uniqueness is unambiguous.
    decision_timestamp = _require_aware_utc(
        decision_timestamp, "decision_timestamp"
    )
    source_candle_timestamp = _require_aware_utc(
        source_candle_timestamp, "source_candle_timestamp"
    )

    created_at = _now_utc()

    # persist (raises DuplicateIntentError on duplicate id or duplicate
    # (symbol, source_candle_timestamp))
    save_intent(
        intent_id=intent_id,
        symbol=symbol,
        side=side,
        decision_timestamp=decision_timestamp.isoformat(),
        source_candle_timestamp=source_candle_timestamp.isoformat(),
        status=status,
        atr=atr,
        created_at=created_at.isoformat(),
        executed_at=None,
        trade_id=None,
        reason=reason,
    )

    return ExecutionIntent(
        intent_id=intent_id,
        symbol=symbol,
        side=side,
        decision_timestamp=decision_timestamp,
        source_candle_timestamp=source_candle_timestamp,
        status=status,
        atr=atr,
        created_at=created_at,
        executed_at=None,
        trade_id=None,
        reason=reason,
    )


def _parse_or_migrate_utc(
    value: str | None,
    field: str,
    intent_id: str,
    migrated: dict[str, str],
) -> datetime | None:
    try:
        return _parse_utc(value, field, intent_id)
    except IntentDataError:
        if value is None:
            raise
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            raise
        aware = parsed.replace(tzinfo=timezone.utc)
        logger.warning(
            "Migrating naive persisted intent timestamp %s.%s=%r to UTC-aware %s",
            intent_id,
            field,
            value,
            aware.isoformat(),
        )
        migrated[field] = aware.isoformat()
        return aware


def _row_to_intent(row: dict) -> ExecutionIntent:
    intent_id = row["intent_id"]
    migrated: dict[str, str] = {}

    decision_ts = _parse_or_migrate_utc(
        row["decision_timestamp"], "decision_timestamp", intent_id, migrated
    )
    source_ts = _parse_or_migrate_utc(
        row["source_candle_timestamp"],
        "source_candle_timestamp",
        intent_id,
        migrated,
    )
    executed_at = _parse_or_migrate_utc(
        row["executed_at"], "executed_at", intent_id, migrated
    )
    executing_at = _parse_or_migrate_utc(
        row.get("executing_at"), "executing_at", intent_id, migrated
    )
    updated_at = _parse_or_migrate_utc(
        row.get("updated_at"), "updated_at", intent_id, migrated
    )

    if migrated:
        db_update_intent_timestamps(intent_id, **migrated)

    return ExecutionIntent(
        intent_id=intent_id,
        symbol=row["symbol"],
        side=row["side"],
        decision_timestamp=decision_ts,
        source_candle_timestamp=source_ts,
        status=row["status"],
        atr=row["atr"],
        created_at=datetime.fromisoformat(row["created_at"]),
        executed_at=executed_at,
        trade_id=row["trade_id"],
        reason=row.get("reason"),
        closed_trade_id=row.get("closed_trade_id"),
        executing_at=executing_at,
        updated_at=updated_at,
    )


def load_pending_intents(status: str | None = None) -> List[ExecutionIntent]:
    # Self-initialising: a lookup must never fail because startup forgot
    # to create the table.
    initialize_pending_intents_database()

    rows = db_load_pending_intents(status=status)

    intents = [_row_to_intent(row) for row in rows]

    # Chronological by source candle (then creation) regardless of how the
    # text columns happen to sort.
    intents.sort(key=lambda i: (i.source_candle_timestamp, i.created_at))

    return intents


def get_intent(intent_id: str) -> ExecutionIntent:
    initialize_pending_intents_database()

    row = get_intent_row(intent_id)

    if row is None:
        raise IntentNotFound(intent_id)

    return _row_to_intent(row)


def update_status(
    *,
    intent_id: str,
    status: str,
    executed_at: datetime | None = None,
    trade_id: str | None = None,
    closed_trade_id: str | None = None,
    reason: str | None = None,
) -> None:
    """
    Move an intent along the state machine with an atomic compare-and-set.

    Raises ValueError for an unknown status, InvalidIntentTransition for a
    transition the state machine forbids, and IntentTransitionConflict if
    the row changed between the read and the write.
    """
    if status not in AllowedStatus:
        raise ValueError("invalid status")

    current = get_intent(intent_id)

    if status not in ALLOWED_TRANSITIONS[current.status]:
        raise InvalidIntentTransition(
            f"intent {intent_id}: {current.status} -> {status} is not allowed"
        )

    now = _now_utc()

    changed = db_transition_intent_status(
        intent_id=intent_id,
        expected_status=current.status,
        new_status=status,
        updated_at=now.isoformat(),
        executing_at=(now.isoformat() if status == "EXECUTING" else None),
        executed_at=(
            None
            if executed_at is None
            else _require_aware_utc(executed_at, "executed_at").isoformat()
        ),
        trade_id=trade_id,
        closed_trade_id=closed_trade_id,
        reason=reason,
    )

    if not changed:
        raise IntentTransitionConflict(
            f"intent {intent_id} changed concurrently; expected "
            f"{current.status} -> {status}"
        )


def claim_for_execution(intent_id: str) -> bool:
    """
    Atomically claim a PENDING intent (PENDING -> EXECUTING).

    Returns False, without raising, when the intent is no longer PENDING
    (someone else claimed, expired or cancelled it). Exactly one caller can
    ever win the claim.
    """
    initialize_pending_intents_database()

    now = _now_utc().isoformat()

    return db_transition_intent_status(
        intent_id=intent_id,
        expected_status="PENDING",
        new_status="EXECUTING",
        updated_at=now,
        executing_at=now,
    )


def release_unexecuted_intent(*, intent_id: str, proof: str) -> None:
    """
    EXECUTING -> PENDING, ONLY for startup reconciliation, and ONLY with
    written proof that no execution took place (for example "no broker
    ledger entry exists for order ids X and Y"). The proof is recorded in
    the intent's reason. An empty proof is rejected.
    """
    if not proof or not proof.strip():
        raise ValueError(
            "releasing an EXECUTING intent requires proof of non-execution"
        )

    initialize_pending_intents_database()

    changed = db_transition_intent_status(
        intent_id=intent_id,
        expected_status="EXECUTING",
        new_status="PENDING",
        updated_at=_now_utc().isoformat(),
        reason=f"released after reconciliation: {proof}",
    )

    if not changed:
        raise IntentTransitionConflict(
            f"intent {intent_id} is not EXECUTING; cannot release"
        )


def delete(intent_id: str) -> None:
    db_delete_intent(intent_id)
