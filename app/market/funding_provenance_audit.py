"""Read-only integrity audit for Phase F source provenance.

The audit accepts an existing SQLite connection and executes SELECT/PRAGMA
statements only. It never opens a database path or mutates database state.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from app.market.funding_provenance import canonical_json_sha256

SCHEMA_VERSION = 1
MAX_BATCH_BYTES = 5 * 1024 * 1024
MAX_RUN_BYTES = 50 * 1024 * 1024


class FundingProvenanceAuditError(RuntimeError):
    """Raised when the audit cannot inspect the expected Phase F schema."""


def _scalar(conn: sqlite3.Connection, sql: str) -> int:
    return int(conn.execute(sql).fetchone()[0])


def _expected_source_id(row: tuple[Any, ...]) -> str:
    (
        exchange, dataset, symbol, settlement, endpoint, requested_from,
        requested_to, fetched_at_utc, response_sha256,
    ) = row
    identity = {
        "exchange": exchange,
        "dataset": dataset,
        "symbol": symbol,
        "settlement": settlement,
        "endpoint": endpoint,
        "requested_from": requested_from,
        "requested_to": requested_to,
        "fetched_at_utc": fetched_at_utc,
        "response_sha256": response_sha256,
    }
    return f"gateio:funding:{canonical_json_sha256(identity)[:32]}"


def audit_funding_provenance_v1(conn: sqlite3.Connection) -> dict[str, Any]:
    """Audit stored source evidence and all provenance relationships read-only."""
    if not isinstance(conn, sqlite3.Connection):
        raise TypeError("conn must be an existing sqlite3.Connection")
    schema = conn.execute(
        "SELECT schema_version FROM funding_provenance_schema_info WHERE singleton=1"
    ).fetchone()
    if schema is None or schema[0] != SCHEMA_VERSION:
        raise FundingProvenanceAuditError("Phase F provenance schema v1 is not initialized")

    violations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    checked_batches = 0
    checked_contract_snapshots = 0
    total_raw_bytes = 0

    batch_rows = conn.execute(
        """SELECT source_id,exchange,dataset,symbol,settlement,endpoint,
                  requested_from,requested_to,fetched_at_utc,source_channel,
                  response_sha256,response_byte_length,raw_response,
                  data_authenticity_verified,authenticity_scope
           FROM funding_source_batches ORDER BY source_id"""
    ).fetchall()
    for row in batch_rows:
        checked_batches += 1
        (
            source_id, exchange, dataset, symbol, settlement, endpoint,
            requested_from, requested_to, fetched_at, source_channel,
            expected_hash, expected_length, raw, authenticity_verified, scope,
        ) = row
        raw_bytes = bytes(raw) if raw is not None else b""
        total_raw_bytes += len(raw_bytes)
        actual_hash = hashlib.sha256(raw_bytes).hexdigest() if raw_bytes else None
        if not raw_bytes:
            violations.append({"kind": "empty_raw_response", "source_id": source_id})
        if len(raw_bytes) != expected_length:
            violations.append({"kind": "raw_length_mismatch", "source_id": source_id,
                               "stored": expected_length, "actual": len(raw_bytes)})
        if actual_hash != expected_hash:
            violations.append({"kind": "raw_sha256_mismatch", "source_id": source_id})
        if len(raw_bytes) > MAX_BATCH_BYTES:
            violations.append({"kind": "batch_size_limit_exceeded", "source_id": source_id,
                               "actual": len(raw_bytes), "limit": MAX_BATCH_BYTES})
        if authenticity_verified != 0 or scope != "response_integrity_only":
            violations.append({"kind": "authenticity_scope_overclaim", "source_id": source_id})
        identity = (
            exchange, dataset, symbol, settlement, endpoint, requested_from,
            requested_to, fetched_at, expected_hash,
        )
        if source_id != _expected_source_id(identity):
            violations.append({"kind": "source_id_identity_mismatch", "source_id": source_id})

    if total_raw_bytes > MAX_RUN_BYTES:
        warnings.append({
            "kind": "cumulative_stored_raw_bytes_above_single_run_cap",
            "actual": total_raw_bytes,
            "limit": MAX_RUN_BYTES,
            "note": "The 50 MiB limit applies per ingestion run, not to the lifetime database total.",
        })

    contract_rows = conn.execute(
        """SELECT snapshot_id,metadata_json,raw_response,raw_response_sha256,
                  raw_response_byte_length,normalized_contract_type,
                  effective_from_utc,effective_to_utc,validity_basis,
                  historical_applicability_verified
           FROM funding_contract_snapshots ORDER BY snapshot_id"""
    ).fetchall()
    for row in contract_rows:
        checked_contract_snapshots += 1
        (
            snapshot_id, metadata_blob, raw, raw_hash, raw_length,
            normalized_type, effective_from, effective_to, validity_basis,
            historical_verified,
        ) = row
        metadata_bytes = bytes(metadata_blob) if metadata_blob is not None else b""
        try:
            metadata = json.loads(metadata_bytes.decode("utf-8"))
            if not isinstance(metadata, dict):
                raise ValueError("metadata_json must decode to an object")
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            violations.append({"kind": "invalid_contract_metadata_json",
                               "snapshot_id": snapshot_id, "detail": str(exc)})
            metadata = None
        raw_bytes = bytes(raw) if raw is not None else None
        if raw_bytes is None:
            if raw_hash is not None or raw_length is not None:
                violations.append({"kind": "partial_contract_raw_metadata",
                                   "snapshot_id": snapshot_id})
            expected_snapshot_id = canonical_json_sha256({
                "metadata": metadata,
                "raw_response_sha256": None,
            }) if metadata is not None else None
        else:
            actual_hash = hashlib.sha256(raw_bytes).hexdigest()
            if actual_hash != raw_hash:
                violations.append({"kind": "contract_raw_sha256_mismatch",
                                   "snapshot_id": snapshot_id})
            if len(raw_bytes) != raw_length:
                violations.append({"kind": "contract_raw_length_mismatch",
                                   "snapshot_id": snapshot_id})
            if len(raw_bytes) > MAX_BATCH_BYTES:
                violations.append({"kind": "contract_raw_size_limit_exceeded",
                                   "snapshot_id": snapshot_id})
            expected_snapshot_id = canonical_json_sha256({
                "metadata": metadata,
                "raw_response_sha256": raw_hash,
            }) if metadata is not None else None
        if expected_snapshot_id is not None and snapshot_id != expected_snapshot_id:
            violations.append({"kind": "contract_snapshot_id_mismatch",
                               "snapshot_id": snapshot_id})
        if (
            normalized_type != "UNKNOWN"
            or effective_from is not None
            or effective_to is not None
            or validity_basis != "UNKNOWN"
            or historical_verified != 0
        ):
            violations.append({"kind": "contract_snapshot_overclaim",
                               "snapshot_id": snapshot_id})

    orphan_batches = conn.execute(
        """SELECT b.source_id FROM funding_source_batches b
           WHERE NOT EXISTS (
               SELECT 1 FROM funding_row_source_links r WHERE r.source_id=b.source_id
           )
           AND NOT EXISTS (
               SELECT 1 FROM funding_manifest_source_links m WHERE m.source_id=b.source_id
           )
           ORDER BY b.source_id"""
    ).fetchall()
    for (source_id,) in orphan_batches:
        warnings.append({"kind": "source_batch_without_links", "source_id": source_id})

    row_link_rows = conn.execute(
        """SELECT l.source_id,l.exchange,l.contract_type,l.symbol,
                  l.funding_time_utc_ms,b.exchange,b.symbol,b.requested_from,b.requested_to
           FROM funding_row_source_links l
           JOIN funding_source_batches b ON b.source_id=l.source_id
           ORDER BY l.source_id,l.funding_time_utc_ms"""
    ).fetchall()
    for link in row_link_rows:
        source_id, link_exchange, contract_type, link_symbol, timestamp_ms, batch_exchange, batch_symbol, start_s, end_s = link
        if link_exchange != batch_exchange or link_symbol != batch_symbol:
            violations.append({"kind": "funding_link_identity_mismatch", "values": list(link)})
        timestamp_s = timestamp_ms // 1000
        if start_s is not None and timestamp_s < start_s:
            violations.append({"kind": "funding_event_before_source_request_range", "source_id": source_id, "timestamp_s": timestamp_s, "requested_from": start_s})
        if end_s is not None and timestamp_s > end_s:
            violations.append({"kind": "funding_event_after_source_request_range", "source_id": source_id, "timestamp_s": timestamp_s, "requested_to": end_s})

    manifest_link_rows = conn.execute(
        """SELECT l.source_id,l.exchange,l.symbol,l.time_window,
                  b.exchange,b.symbol,b.requested_from,b.requested_to
           FROM funding_manifest_source_links l
           JOIN funding_source_batches b ON b.source_id=l.source_id
           ORDER BY l.source_id,l.time_window"""
    ).fetchall()
    for link in manifest_link_rows:
        source_id, link_exchange, link_symbol, window, batch_exchange, batch_symbol, requested_from, requested_to = link
        if link_exchange != batch_exchange or link_symbol != batch_symbol:
            violations.append({"kind": "manifest_link_identity_mismatch", "values": list(link)})
        try:
            pieces = str(window).split("/")
            if len(pieces) != 2:
                raise ValueError("expected start/end")
            window_start, window_end = map(int, pieces)
            if window_start <= 0 or window_end < window_start:
                raise ValueError("invalid window bounds")
        except (TypeError, ValueError) as exc:
            violations.append({"kind": "invalid_manifest_window", "source_id": source_id, "window": window, "detail": str(exc)})
            continue
        if requested_from is not None and requested_from > window_end:
            violations.append({"kind": "manifest_link_outside_request_range", "source_id": source_id, "window": window})
        if requested_to is not None and requested_to < window_start:
            violations.append({"kind": "manifest_link_outside_request_range", "source_id": source_id, "window": window})
        matching_event = conn.execute(
            """SELECT 1 FROM funding_row_source_links r
               WHERE r.source_id=? AND r.exchange=? AND r.symbol=?
                 AND r.funding_time_utc_ms BETWEEN ? AND ?
               LIMIT 1""",
            (source_id, link_exchange, link_symbol, window_start * 1000, window_end * 1000),
        ).fetchone()
        if matching_event is None:
            violations.append({
                "kind": "manifest_link_without_matching_funding_event",
                "source_id": source_id,
                "window": window,
            })

    fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    for violation in fk_violations:
        violations.append({"kind": "foreign_key_violation", "values": list(violation)})

    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        violations.append({"kind": "sqlite_integrity_check_failed", "detail": integrity})

    counts = {
        "source_batches": len(batch_rows),
        "funding_row_source_links": _scalar(conn, "SELECT COUNT(*) FROM funding_row_source_links"),
        "funding_manifest_source_links": _scalar(conn, "SELECT COUNT(*) FROM funding_manifest_source_links"),
        "contract_snapshots": len(contract_rows),
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "PASS" if not violations else "FAIL",
        "counts": counts,
        "checked_source_batches": checked_batches,
        "checked_contract_snapshots": checked_contract_snapshots,
        "raw_response_bytes_total": total_raw_bytes,
        "sqlite_integrity_check": integrity,
        "foreign_key_violation_count": len(fk_violations),
        "violations": violations,
        "warnings": warnings,
        "read_only": True,
    }
