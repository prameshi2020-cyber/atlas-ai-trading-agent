"""Isolated durable checkpoint store for funding-history acquisition.

This module accepts a caller-owned SQLite connection and never opens a path,
performs network I/O, or writes to ATLAS production databases.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Mapping, Sequence

SCHEMA_VERSION = 2
MAX_LEAF_RAW_BYTES = 5 * 1024 * 1024
MAX_RUN_RAW_BYTES = 50 * 1024 * 1024


class AcquisitionCheckpointError(RuntimeError):
    """Raised when checkpoint state or evidence is inconsistent."""


def _require_integer(value: Any, name: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def initialize_checkpoint_schema(conn: sqlite3.Connection) -> None:
    if not isinstance(conn, sqlite3.Connection):
        raise TypeError("conn must be an existing sqlite3.Connection")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS acquisition_checkpoint_schema (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            schema_version INTEGER NOT NULL
        );
        INSERT OR IGNORE INTO acquisition_checkpoint_schema(singleton,schema_version)
        VALUES(1,2);
        CREATE TABLE IF NOT EXISTS acquisition_runs (
            run_id TEXT PRIMARY KEY,
            exchange TEXT NOT NULL,
            symbol TEXT NOT NULL,
            dataset TEXT NOT NULL,
            requested_from INTEGER NOT NULL,
            requested_to INTEGER NOT NULL,
            api_limit INTEGER NOT NULL,
            boundary_semantics TEXT NOT NULL,
            created_at_utc TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('RUNNING','COMPLETE','FAILED'))
        );
        CREATE TABLE IF NOT EXISTS acquisition_leaves (
            run_id TEXT NOT NULL REFERENCES acquisition_runs(run_id) ON DELETE CASCADE,
            range_from INTEGER NOT NULL,
            range_to INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('PENDING','COMPLETE')),
            source_id TEXT,
            raw_response BLOB,
            response_sha256 TEXT,
            response_byte_length INTEGER,
            record_count INTEGER,
            completed_at_utc TEXT,
            provenance_json TEXT,
            request_params_json TEXT,
            records_json TEXT,
            envelope_sha256 TEXT,
            PRIMARY KEY(run_id,range_from,range_to),
            CHECK(range_to >= range_from),
            CHECK(
                (status='PENDING' AND source_id IS NULL AND raw_response IS NULL
                 AND response_sha256 IS NULL AND response_byte_length IS NULL
                 AND record_count IS NULL AND completed_at_utc IS NULL)
                OR
                (status='COMPLETE' AND source_id IS NOT NULL AND raw_response IS NOT NULL
                 AND response_sha256 IS NOT NULL AND response_byte_length IS NOT NULL
                 AND record_count IS NOT NULL AND completed_at_utc IS NOT NULL)
            )
        );
        CREATE INDEX IF NOT EXISTS idx_acquisition_leaves_status
        ON acquisition_leaves(run_id,status,range_from);
        """
    )
    row = conn.execute(
        "SELECT schema_version FROM acquisition_checkpoint_schema WHERE singleton=1"
    ).fetchone()
    if row is not None and row[0] == 1:
        columns = {item[1] for item in conn.execute("PRAGMA table_info(acquisition_leaves)")}
        for name in ("provenance_json", "request_params_json", "records_json", "envelope_sha256"):
            if name not in columns:
                conn.execute(f"ALTER TABLE acquisition_leaves ADD COLUMN {name} TEXT")
        conn.execute("UPDATE acquisition_checkpoint_schema SET schema_version=2 WHERE singleton=1")
        conn.commit()
        row = (2,)
    if row is None or row[0] != SCHEMA_VERSION:
        raise AcquisitionCheckpointError("unsupported acquisition checkpoint schema")


def create_acquisition_run(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    symbol: str,
    requested_from: int,
    requested_to: int,
    api_limit: int,
    created_at_utc: str,
    ranges: Sequence[tuple[int, int]],
    exchange: str = "gateio",
    dataset: str = "funding_rates_v2",
    boundary_semantics: str = "UNVERIFIED",
) -> None:
    if not isinstance(run_id, str) or not run_id.strip() or not isinstance(symbol, str) or not symbol.strip() or not isinstance(created_at_utc, str) or not created_at_utc.strip():
        raise ValueError("run_id, symbol, and created_at_utc are required non-empty strings")
    requested_from = _require_integer(requested_from, "requested_from", minimum=1)
    requested_to = _require_integer(requested_to, "requested_to", minimum=1)
    if requested_to < requested_from:
        raise ValueError("invalid requested time range")
    if isinstance(api_limit, bool) or not isinstance(api_limit, int) or not 1 <= api_limit <= 1000:
        raise ValueError("api_limit must be between 1 and 1000")
    if not isinstance(ranges, Sequence) or isinstance(ranges, (str, bytes, bytearray)):
        raise ValueError("ranges must be a sequence of integer range pairs")
    normalized = []
    for index, item in enumerate(ranges):
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise ValueError(f"ranges[{index}] must contain exactly two integer bounds")
        start = _require_integer(item[0], f"ranges[{index}].start", minimum=1)
        end = _require_integer(item[1], f"ranges[{index}].end", minimum=1)
        normalized.append((start, end))
    if len(set(normalized)) != len(normalized):
        raise ValueError("checkpoint ranges must not contain duplicates")
    normalized = sorted(normalized)
    if not normalized or any(a < requested_from or b > requested_to or b < a for a, b in normalized):
        raise ValueError("ranges must be non-empty and contained in requested range")
    for field_name, field_value in (("exchange", exchange), ("dataset", dataset), ("boundary_semantics", boundary_semantics)):
        if not isinstance(field_value, str) or not field_value.strip():
            raise ValueError(f"{field_name} must be a non-empty string")
    for previous, current in zip(normalized, normalized[1:]):
        if current[0] <= previous[1]:
            raise ValueError("checkpoint ranges must not overlap")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """INSERT INTO acquisition_runs(
                run_id,exchange,symbol,dataset,requested_from,requested_to,
                api_limit,boundary_semantics,created_at_utc,status
            ) VALUES(?,?,?,?,?,?,?,?,?,'RUNNING')""",
            (run_id, exchange, symbol.upper(), dataset, requested_from,
             requested_to, api_limit, boundary_semantics, created_at_utc),
        )
        conn.executemany(
            """INSERT INTO acquisition_leaves(
                run_id,range_from,range_to,status
            ) VALUES(?,?,?,'PENDING')""",
            [(run_id, a, b) for a, b in normalized],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def record_completed_leaf(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    range_from: int,
    range_to: int,
    source_id: str,
    raw_response: bytes,
    record_count: int,
    completed_at_utc: str,
    batch_envelope: Mapping[str, Any] | None = None,
) -> str:
    range_from = _require_integer(range_from, "range_from", minimum=1)
    range_to = _require_integer(range_to, "range_to", minimum=1)
    if range_to < range_from:
        raise ValueError("range_to must be >= range_from")
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("run_id is required")
    if not isinstance(raw_response, bytes) or not raw_response:
        raise ValueError("raw_response must be non-empty bytes")
    if len(raw_response) > MAX_LEAF_RAW_BYTES:
        raise ValueError(f"raw_response exceeds {MAX_LEAF_RAW_BYTES} byte checkpoint leaf limit")
    if not isinstance(source_id, str) or not source_id.strip() or not isinstance(completed_at_utc, str) or not completed_at_utc.strip():
        raise ValueError("source_id and completed_at_utc are required non-empty strings")
    if isinstance(record_count, bool) or not isinstance(record_count, int) or record_count < 0:
        raise ValueError("record_count must be a non-negative integer")
    envelope_json = None
    envelope_hash = None
    provenance_json = request_params_json = records_json = None
    if batch_envelope is not None:
        if not isinstance(batch_envelope, Mapping):
            raise ValueError("batch_envelope must be a mapping")
        provenance = batch_envelope.get("provenance")
        request_params = batch_envelope.get("request_params")
        records = batch_envelope.get("records")
        if not isinstance(provenance, Mapping) or not isinstance(request_params, Mapping) or not isinstance(records, list):
            raise ValueError("batch_envelope requires provenance, request_params, and records")
        if batch_envelope.get("raw_response") != raw_response or len(records) != record_count:
            raise ValueError("batch_envelope raw bytes or record count do not match checkpoint leaf")
        try:
            provenance_json = json.dumps(dict(provenance), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
            request_params_json = json.dumps(dict(request_params), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
            records_json = json.dumps(records, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError("batch_envelope must contain finite JSON-compatible values") from exc
        envelope_payload = {"provenance": json.loads(provenance_json), "request_params": json.loads(request_params_json), "records": json.loads(records_json)}
        envelope_hash = hashlib.sha256(json.dumps(envelope_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()
    digest = hashlib.sha256(raw_response).hexdigest()
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            """SELECT status,source_id,raw_response,response_sha256,
                      response_byte_length,record_count,completed_at_utc,
                      provenance_json,request_params_json,records_json,envelope_sha256
               FROM acquisition_leaves
               WHERE run_id=? AND range_from=? AND range_to=?""",
            (run_id, range_from, range_to),
        ).fetchone()
        if row is None:
            raise AcquisitionCheckpointError("checkpoint leaf does not exist")
        expected = ("COMPLETE", source_id, raw_response, digest, len(raw_response),
                    record_count, completed_at_utc, provenance_json, request_params_json,
                    records_json, envelope_hash)
        if row[0] == "COMPLETE":
            stored = tuple(bytes(v) if isinstance(v, (bytes, bytearray, memoryview)) else v for v in row)
            if stored != expected:
                raise AcquisitionCheckpointError("completed leaf conflicts with existing evidence")
            conn.commit()
            return digest
        current_bytes = conn.execute(
            "SELECT COALESCE(SUM(response_byte_length),0) FROM acquisition_leaves "
            "WHERE run_id=? AND status='COMPLETE'",
            (run_id,),
        ).fetchone()[0]
        if current_bytes + len(raw_response) > MAX_RUN_RAW_BYTES:
            raise ValueError(f"completed checkpoint evidence would exceed {MAX_RUN_RAW_BYTES} byte run limit")
        conn.execute(
            """UPDATE acquisition_leaves SET status='COMPLETE',source_id=?,
               raw_response=?,response_sha256=?,response_byte_length=?,
               record_count=?,completed_at_utc=?,provenance_json=?,
               request_params_json=?,records_json=?,envelope_sha256=?
               WHERE run_id=? AND range_from=? AND range_to=? AND status='PENDING'""",
            (source_id, sqlite3.Binary(raw_response), digest, len(raw_response),
             record_count, completed_at_utc, provenance_json, request_params_json,
             records_json, envelope_hash, run_id, range_from, range_to),
        )
        conn.commit()
        return digest
    except Exception:
        conn.rollback()
        raise


def load_completed_leaves(conn: sqlite3.Connection, run_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT range_from,range_to,source_id,raw_response,response_sha256,
                  response_byte_length,record_count,completed_at_utc,
                  provenance_json,request_params_json,records_json,envelope_sha256
           FROM acquisition_leaves
           WHERE run_id=? AND status='COMPLETE'
           ORDER BY range_from,range_to""",
        (run_id,),
    ).fetchall()
    result = []
    for row in rows:
        raw = bytes(row[3])
        digest = hashlib.sha256(raw).hexdigest()
        if digest != row[4] or len(raw) != row[5]:
            raise AcquisitionCheckpointError(
                f"stored checkpoint evidence failed integrity check for [{row[0]},{row[1]}]"
            )
        envelope = None
        if row[8] is not None:
            if not all(row[index] is not None for index in (9, 10, 11)):
                raise AcquisitionCheckpointError("checkpoint batch envelope is incomplete")
            payload = {
                "provenance": json.loads(row[8]),
                "request_params": json.loads(row[9]),
                "records": json.loads(row[10]),
            }
            envelope_bytes = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
            envelope_digest = hashlib.sha256(envelope_bytes).hexdigest()
            if envelope_digest != row[11] or not isinstance(payload["records"], list) or len(payload["records"]) != row[6]:
                raise AcquisitionCheckpointError("stored checkpoint batch envelope failed integrity check")
            envelope = {**payload, "raw_response": raw}
        elif any(row[index] is not None for index in (9, 10, 11)):
            raise AcquisitionCheckpointError("checkpoint batch envelope metadata is inconsistent")
        result.append({
            "range_from": row[0], "range_to": row[1], "source_id": row[2],
            "raw_response": raw, "response_sha256": digest,
            "record_count": row[6], "completed_at_utc": row[7],
            "batch_envelope": envelope,
        })
    return result


def pending_ranges(conn: sqlite3.Connection, run_id: str) -> list[tuple[int, int]]:
    return [
        (row[0], row[1])
        for row in conn.execute(
            """SELECT range_from,range_to FROM acquisition_leaves
               WHERE run_id=? AND status='PENDING' ORDER BY range_from,range_to""",
            (run_id,),
        ).fetchall()
    ]


def refresh_run_status(conn: sqlite3.Connection, run_id: str) -> str:
    row = conn.execute(
        "SELECT COUNT(*),SUM(status='COMPLETE') FROM acquisition_leaves WHERE run_id=?",
        (run_id,),
    ).fetchone()
    if row is None or row[0] == 0:
        raise AcquisitionCheckpointError("run has no registered checkpoint leaves")
    status = "COMPLETE" if row[0] == row[1] else "RUNNING"
    conn.execute(
        "UPDATE acquisition_runs SET status=? WHERE run_id=?",
        (status, run_id),
    )
    conn.commit()
    return status
