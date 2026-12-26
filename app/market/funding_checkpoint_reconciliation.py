"""Crash-safe replay of durable acquisition leaves into provenance storage.

This orchestration is opt-in and accepts caller-owned SQLite connections only.
It performs no network I/O and never opens database paths.
"""
from __future__ import annotations

import hashlib
import sqlite3
from typing import Any, Mapping

from app.market.funding_acquisition_checkpoint import (
    initialize_checkpoint_schema,
    load_completed_leaves,
)
from app.market.funding_provenance_audit import audit_funding_provenance_v1
from app.market.funding_provenance_v2_store import persist_funding_batches_v2


class AcquisitionReconciliationError(RuntimeError):
    """Raised when checkpoint and provenance evidence cannot be reconciled."""


def initialize_reconciliation_schema(checkpoint_conn: sqlite3.Connection) -> None:
    """Additive checkpoint-side ledger; compatible with checkpoint schema v1."""
    initialize_checkpoint_schema(checkpoint_conn)
    checkpoint_conn.execute(
        """
        CREATE TABLE IF NOT EXISTS acquisition_reconciliations (
            run_id TEXT NOT NULL,
            range_from INTEGER NOT NULL,
            range_to INTEGER NOT NULL,
            source_id TEXT NOT NULL,
            response_sha256 TEXT NOT NULL,
            provenance_audit_status TEXT NOT NULL CHECK(provenance_audit_status='PASS'),
            reconciled_at_utc TEXT NOT NULL,
            PRIMARY KEY(run_id,range_from,range_to),
            FOREIGN KEY(run_id,range_from,range_to)
                REFERENCES acquisition_leaves(run_id,range_from,range_to)
        )
        """
    )
    checkpoint_conn.commit()


def reconcile_checkpoint_leaf(
    checkpoint_conn: sqlite3.Connection,
    provenance_conn: sqlite3.Connection,
    *,
    run_id: str,
    range_from: int,
    range_to: int,
    batch: Mapping[str, Any] | None = None,
    reconciled_at_utc: str,
) -> dict[str, Any]:
    """Replay one exact checkpoint leaf; safe to retry after either DB commit.

    Prefer the envelope durably stored with the checkpoint leaf. A caller may
    supply the original envelope for legacy v1 leaves, but it must match exact
    checkpoint evidence. No metadata or fetch timestamp is reconstructed.
    """
    if not isinstance(checkpoint_conn, sqlite3.Connection) or not isinstance(provenance_conn, sqlite3.Connection):
        raise TypeError("both database arguments must be existing sqlite3.Connection objects")
    if not reconciled_at_utc:
        raise ValueError("reconciled_at_utc is required")
    initialize_reconciliation_schema(checkpoint_conn)

    run = checkpoint_conn.execute(
        "SELECT exchange,symbol,dataset FROM acquisition_runs WHERE run_id=?",
        (run_id,),
    ).fetchone()
    if run is None:
        raise AcquisitionReconciliationError("checkpoint run does not exist")
    leaves = load_completed_leaves(checkpoint_conn, run_id)
    leaf = next((x for x in leaves if x["range_from"] == range_from and x["range_to"] == range_to), None)
    if leaf is None:
        raise AcquisitionReconciliationError("checkpoint leaf is missing or not complete")
    if batch is None:
        batch = leaf.get("batch_envelope")
    if not isinstance(batch, Mapping) or not isinstance(batch.get("provenance"), Mapping):
        raise AcquisitionReconciliationError("original collector batch provenance envelope is required")
    provenance = batch["provenance"]
    raw = batch.get("raw_response")
    records = batch.get("records")
    if not isinstance(raw, bytes) or raw != leaf["raw_response"]:
        raise AcquisitionReconciliationError("batch raw response differs from durable checkpoint evidence")
    digest = hashlib.sha256(raw).hexdigest()
    if digest != leaf["response_sha256"]:
        raise AcquisitionReconciliationError("checkpoint response digest mismatch")
    if str(provenance.get("source_id")) != leaf["source_id"]:
        raise AcquisitionReconciliationError("batch source_id differs from checkpoint")
    if provenance.get("requested_from") != range_from or provenance.get("requested_to") != range_to:
        raise AcquisitionReconciliationError("batch requested range differs from checkpoint leaf")
    if str(provenance.get("symbol", "")).upper() != str(run[1]).upper():
        raise AcquisitionReconciliationError("batch symbol differs from checkpoint run")
    if str(provenance.get("exchange", "")).lower() != str(run[0]).lower():
        raise AcquisitionReconciliationError("batch exchange differs from checkpoint run")
    if str(provenance.get("dataset", "")) != "funding_rate":
        raise AcquisitionReconciliationError("unexpected provenance dataset")
    if not isinstance(records, list) or len(records) != leaf["record_count"]:
        raise AcquisitionReconciliationError("normalized record count differs from checkpoint")
    for record in records:
        timestamp = record.get("timestamp") if isinstance(record, Mapping) else None
        if isinstance(timestamp, bool) or not isinstance(timestamp, int) or not range_from <= timestamp <= range_to:
            raise AcquisitionReconciliationError("normalized event timestamp is outside checkpoint leaf")

    marker = checkpoint_conn.execute(
        """SELECT source_id,response_sha256 FROM acquisition_reconciliations
           WHERE run_id=? AND range_from=? AND range_to=?""",
        (run_id, range_from, range_to),
    ).fetchone()
    if marker is not None and marker != (leaf["source_id"], digest):
        raise AcquisitionReconciliationError("existing reconciliation marker conflicts with checkpoint evidence")

    if provenance_conn.in_transaction:
        raise AcquisitionReconciliationError(
            "provenance connection already has an active transaction; reconciliation requires exclusive transaction ownership"
        )
    try:
        # The adapter uses a SAVEPOINT. An explicit outer transaction ensures
        # releasing that SAVEPOINT does not commit before this coordinator does.
        provenance_conn.execute("BEGIN IMMEDIATE")
        counts = persist_funding_batches_v2(provenance_conn, [batch])
        # Commit provenance first. If the process dies before the checkpoint
        # marker, a retry is safe because source_id/raw bytes are idempotent.
        provenance_conn.commit()
    except Exception:
        if provenance_conn.in_transaction:
            provenance_conn.rollback()
        raise

    audit = audit_funding_provenance_v1(provenance_conn)
    if audit.get("status") != "PASS":
        raise AcquisitionReconciliationError("provenance audit did not PASS; checkpoint remains unreconciled")
    stored = provenance_conn.execute(
        """SELECT response_sha256,response_byte_length,raw_response
           FROM funding_source_batches WHERE source_id=?""",
        (leaf["source_id"],),
    ).fetchone()
    if stored is None or stored[0] != digest or stored[1] != len(raw) or bytes(stored[2]) != raw:
        raise AcquisitionReconciliationError("provenance source batch read-back does not match checkpoint")

    checkpoint_conn.execute(
        """INSERT OR IGNORE INTO acquisition_reconciliations(
            run_id,range_from,range_to,source_id,response_sha256,
            provenance_audit_status,reconciled_at_utc
        ) VALUES(?,?,?,?,?,'PASS',?)""",
        (run_id, range_from, range_to, leaf["source_id"], digest, reconciled_at_utc),
    )
    checkpoint_conn.commit()
    final_marker = checkpoint_conn.execute(
        """SELECT source_id,response_sha256,provenance_audit_status
           FROM acquisition_reconciliations
           WHERE run_id=? AND range_from=? AND range_to=?""",
        (run_id, range_from, range_to),
    ).fetchone()
    if final_marker != (leaf["source_id"], digest, "PASS"):
        raise AcquisitionReconciliationError("checkpoint reconciliation marker read-back failed")
    return {"status": "RECONCILED", "source_id": leaf["source_id"], "response_sha256": digest,
            "audit_status": audit["status"], "counts": counts}


def reconcile_checkpoint_run(
    checkpoint_conn: sqlite3.Connection,
    provenance_conn: sqlite3.Connection,
    *,
    run_id: str,
    reconciled_at_utc: str,
) -> dict[str, Any]:
    """Resume every completed, not-yet-reconciled leaf in deterministic order.

    Each leaf is its own provenance-first idempotent unit. If a later leaf fails,
    earlier PASS markers remain durable and the next invocation skips them.
    """
    if not run_id or not reconciled_at_utc:
        raise ValueError("run_id and reconciled_at_utc are required")
    initialize_reconciliation_schema(checkpoint_conn)
    run_exists = checkpoint_conn.execute(
        "SELECT 1 FROM acquisition_runs WHERE run_id=?", (run_id,)
    ).fetchone()
    if run_exists is None:
        raise AcquisitionReconciliationError("checkpoint run does not exist")
    total_leaves, pending_acquisition = checkpoint_conn.execute(
        """SELECT COUNT(*),SUM(status='PENDING') FROM acquisition_leaves
           WHERE run_id=?""", (run_id,)
    ).fetchone()
    if not total_leaves:
        raise AcquisitionReconciliationError("run has no registered checkpoint leaves")
    pending_acquisition = int(pending_acquisition or 0)
    leaves = load_completed_leaves(checkpoint_conn, run_id)
    reconciled = []
    skipped = []
    for leaf in leaves:
        marker = checkpoint_conn.execute(
            """SELECT source_id,response_sha256,provenance_audit_status
               FROM acquisition_reconciliations
               WHERE run_id=? AND range_from=? AND range_to=?""",
            (run_id, leaf["range_from"], leaf["range_to"]),
        ).fetchone()
        expected = (leaf["source_id"], leaf["response_sha256"], "PASS")
        if marker is not None:
            if marker != expected:
                raise AcquisitionReconciliationError(
                    f"existing reconciliation marker conflicts for range [{leaf['range_from']},{leaf['range_to']}]"
                )
            skipped.append((leaf["range_from"], leaf["range_to"]))
            continue
        if leaf.get("batch_envelope") is None:
            raise AcquisitionReconciliationError(
                f"completed leaf [{leaf['range_from']},{leaf['range_to']}] has no durable envelope; legacy batch input is required"
            )
        result = reconcile_checkpoint_leaf(
            checkpoint_conn, provenance_conn,
            run_id=run_id,
            range_from=leaf["range_from"],
            range_to=leaf["range_to"],
            reconciled_at_utc=reconciled_at_utc,
        )
        reconciled.append(result)
    remaining = checkpoint_conn.execute(
        """SELECT COUNT(*) FROM acquisition_leaves l
           LEFT JOIN acquisition_reconciliations r
             ON r.run_id=l.run_id AND r.range_from=l.range_from AND r.range_to=l.range_to
           WHERE l.run_id=? AND l.status='COMPLETE' AND r.run_id IS NULL""",
        (run_id,),
    ).fetchone()[0]
    complete = remaining == 0 and pending_acquisition == 0
    return {
        "status": "RECONCILED" if complete else "PARTIAL",
        "reconciled_count": len(reconciled),
        "already_reconciled_count": len(skipped),
        "remaining_count": remaining,
        "pending_acquisition_count": pending_acquisition,
        "reconciled_ranges": [(x["source_id"], x["response_sha256"]) for x in reconciled],
        "skipped_ranges": skipped,
    }
