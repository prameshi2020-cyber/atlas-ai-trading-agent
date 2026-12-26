"""Isolated SQLite persistence for opt-in funding provenance.

The caller supplies an already-open SQLite connection. This module never opens
paths, performs network I/O, or selects a production database.
"""
from __future__ import annotations

import json
import math
import sqlite3
from typing import Any, Mapping

from app.market.funding_provenance import (
    build_funding_source_provenance,
    canonical_json_bytes,
    canonical_json_sha256,
)


SCHEMA_VERSION = 1


def initialize_provenance_store(conn: sqlite3.Connection) -> None:
    """Create the isolated prototype schema on the caller's connection.

    The prototype schema uses a separate funding_observations key model and is
    intentionally incompatible with the Phase F production migration. Refuse
    to initialize it in a migrated Shadow DB rather than silently creating a
    parallel observation table or reusing an incompatible link table.
    """
    production_marker = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='funding_provenance_schema_info'"
    ).fetchone()
    if production_marker is not None:
        raise RuntimeError(
            "prototype provenance store cannot run on the production Phase F schema; "
            "use a production-schema adapter"
        )
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS provenance_schema_info (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            schema_version INTEGER NOT NULL
        );
        INSERT OR IGNORE INTO provenance_schema_info(singleton, schema_version)
        VALUES (1, 1);

        CREATE TABLE IF NOT EXISTS funding_source_batches (
            source_id TEXT PRIMARY KEY,
            exchange TEXT NOT NULL,
            dataset TEXT NOT NULL,
            symbol TEXT NOT NULL,
            settlement TEXT NOT NULL,
            endpoint TEXT NOT NULL,
            requested_from INTEGER,
            requested_to INTEGER,
            fetched_at_utc TEXT NOT NULL,
            source_channel TEXT NOT NULL,
            response_sha256 TEXT NOT NULL CHECK (length(response_sha256) = 64),
            response_byte_length INTEGER NOT NULL CHECK (response_byte_length > 0),
            raw_response BLOB NOT NULL,
            data_authenticity_verified INTEGER NOT NULL DEFAULT 0
                CHECK (data_authenticity_verified IN (0, 1)),
            authenticity_scope TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS funding_observations (
            exchange TEXT NOT NULL,
            contract_type TEXT NOT NULL CHECK (contract_type = 'UNKNOWN'),
            settlement_asset TEXT NOT NULL,
            symbol TEXT NOT NULL,
            funding_time_utc_ms INTEGER NOT NULL,
            funding_rate REAL NOT NULL,
            observed_at_utc TEXT NOT NULL,
            PRIMARY KEY(exchange, contract_type, settlement_asset, symbol, funding_time_utc_ms)
        );

        CREATE TABLE IF NOT EXISTS funding_row_source_links (
            exchange TEXT NOT NULL,
            contract_type TEXT NOT NULL,
            settlement_asset TEXT NOT NULL,
            symbol TEXT NOT NULL,
            funding_time_utc_ms INTEGER NOT NULL,
            source_id TEXT NOT NULL,
            PRIMARY KEY(
                exchange, contract_type, settlement_asset, symbol,
                funding_time_utc_ms, source_id
            ),
            FOREIGN KEY(
                exchange, contract_type, settlement_asset, symbol, funding_time_utc_ms
            ) REFERENCES funding_observations(
                exchange, contract_type, settlement_asset, symbol, funding_time_utc_ms
            ) ON DELETE RESTRICT,
            FOREIGN KEY(source_id) REFERENCES funding_source_batches(source_id)
                ON DELETE RESTRICT
        );

        CREATE TABLE IF NOT EXISTS funding_contract_snapshots (
            snapshot_id TEXT PRIMARY KEY,
            exchange TEXT NOT NULL,
            settlement TEXT NOT NULL,
            contract_name TEXT,
            observed_at_utc TEXT NOT NULL,
            raw_contract_type TEXT,
            normalized_contract_type TEXT NOT NULL CHECK (normalized_contract_type = 'UNKNOWN'),
            effective_from_utc TEXT,
            effective_to_utc TEXT,
            validity_basis TEXT NOT NULL CHECK (validity_basis = 'UNKNOWN'),
            historical_applicability_verified INTEGER NOT NULL DEFAULT 0
                CHECK (historical_applicability_verified IN (0, 1)),
            metadata_json BLOB NOT NULL,
            raw_response BLOB,
            raw_response_sha256 TEXT,
            raw_response_byte_length INTEGER,
            CHECK (
                (raw_response IS NULL AND raw_response_sha256 IS NULL AND raw_response_byte_length IS NULL)
                OR
                (raw_response IS NOT NULL AND length(raw_response_sha256) = 64
                 AND raw_response_byte_length = length(raw_response))
            )
        );
        """
    )
    version = conn.execute(
        "SELECT schema_version FROM provenance_schema_info WHERE singleton=1"
    ).fetchone()[0]
    if version != SCHEMA_VERSION:
        raise ValueError(f"unsupported provenance schema version: {version}")


def _validate_batch(batch: Mapping[str, Any]) -> tuple[dict[str, Any], bytes, list[dict[str, Any]]]:
    if not isinstance(batch, Mapping):
        raise ValueError("batch must be a mapping")
    provenance = batch.get("provenance")
    raw = batch.get("raw_response")
    records = batch.get("records")
    if not isinstance(provenance, Mapping):
        raise ValueError("batch.provenance must be a mapping")
    if not isinstance(raw, bytes) or not raw:
        raise ValueError("batch.raw_response must be non-empty bytes")
    if not isinstance(records, list):
        raise ValueError("batch.records must be a list")

    required = (
        "symbol", "settlement", "endpoint", "requested_from",
        "requested_to", "fetched_at_utc",
    )
    if any(key not in provenance for key in required):
        raise ValueError("provenance envelope is missing required fields")
    from datetime import datetime
    try:
        fetched_at = datetime.fromisoformat(str(provenance["fetched_at_utc"]))
    except ValueError as exc:
        raise ValueError("invalid fetched_at_utc") from exc
    expected = build_funding_source_provenance(
        symbol=str(provenance["symbol"]),
        settlement=str(provenance["settlement"]),
        endpoint=str(provenance["endpoint"]),
        requested_from=provenance["requested_from"],
        requested_to=provenance["requested_to"],
        fetched_at=fetched_at,
        raw_response=raw,
    )
    if dict(provenance) != expected:
        raise ValueError("provenance envelope does not match the supplied raw response")

    try:
        decoded = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("raw response is not valid JSON") from exc
    if not isinstance(decoded, list):
        raise ValueError("funding response JSON must be a list")

    raw_pairs: set[tuple[int, float]] = set()
    for item in decoded:
        if not isinstance(item, dict):
            continue
        try:
            stamp = int(item.get("t"))
            rate = float(item.get("r"))
        except (TypeError, ValueError, OverflowError):
            continue
        if stamp > 0 and math.isfinite(rate) and abs(rate) <= 0.10:
            raw_pairs.add((stamp, rate))

    normalized_records: list[dict[str, Any]] = []
    seen: set[int] = set()
    for row in records:
        if not isinstance(row, Mapping):
            raise ValueError("each funding record must be a mapping")
        symbol = str(row.get("symbol", "")).strip().upper()
        stamp = row.get("timestamp")
        rate = row.get("funding_rate")
        if symbol != str(provenance["symbol"]).upper():
            raise ValueError("record symbol does not match provenance symbol")
        if isinstance(stamp, bool) or not isinstance(stamp, int) or stamp <= 0:
            raise ValueError("record timestamp must be a positive integer Unix timestamp")
        if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not math.isfinite(float(rate)):
            raise ValueError("record funding_rate must be finite numeric")
        if abs(float(rate)) > 0.10 or stamp not in {pair[0] for pair in raw_pairs}:
            raise ValueError("record is not supported by the raw response")
        requested_from = provenance["requested_from"]
        requested_to = provenance["requested_to"]
        if requested_from is not None and stamp < requested_from:
            raise ValueError("record timestamp is before the requested time range")
        if requested_to is not None and stamp > requested_to:
            raise ValueError("record timestamp is after the requested time range")
        if (stamp, float(rate)) not in raw_pairs:
            raise ValueError("record rate does not match the raw response")
        if stamp in seen:
            raise ValueError("duplicate funding timestamp within one batch")
        seen.add(stamp)
        normalized_records.append({
            "symbol": symbol,
            "timestamp": stamp,
            "funding_rate": float(rate),
        })
    return dict(provenance), raw, normalized_records


def persist_funding_batch(conn: sqlite3.Connection, batch: Mapping[str, Any]) -> dict[str, int]:
    """Atomically persist one exact raw response and its normalized row links."""
    if not isinstance(conn, sqlite3.Connection):
        raise TypeError("conn must be an existing sqlite3.Connection")
    provenance, raw, records = _validate_batch(batch)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("SAVEPOINT funding_provenance_batch")
    try:
        source_id = provenance["source_id"]
        existing = conn.execute(
            "SELECT response_sha256, raw_response FROM funding_source_batches WHERE source_id=?",
            (source_id,),
        ).fetchone()
        if existing is None:
            conn.execute(
                """INSERT INTO funding_source_batches(
                    source_id, exchange, dataset, symbol, settlement, endpoint,
                    requested_from, requested_to, fetched_at_utc, source_channel,
                    response_sha256, response_byte_length, raw_response,
                    data_authenticity_verified, authenticity_scope
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    source_id, provenance["exchange"], provenance["dataset"],
                    provenance["symbol"], provenance["settlement"], provenance["endpoint"],
                    provenance["requested_from"], provenance["requested_to"],
                    provenance["fetched_at_utc"], provenance["source_channel"],
                    provenance["response_sha256"], provenance["response_byte_length"],
                    sqlite3.Binary(raw), 0, provenance["authenticity_scope"],
                ),
            )
        elif existing[0] != provenance["response_sha256"] or bytes(existing[1]) != raw:
            raise ValueError("source_id already exists with different raw response bytes")

        inserted_observations = 0
        inserted_links = 0
        for row in records:
            key = (
                provenance["exchange"], "UNKNOWN", provenance["settlement"].upper(),
                row["symbol"], row["timestamp"] * 1000,
            )
            existing_row = conn.execute(
                """SELECT funding_rate FROM funding_observations
                   WHERE exchange=? AND contract_type=? AND settlement_asset=?
                     AND symbol=? AND funding_time_utc_ms=?""",
                key,
            ).fetchone()
            if existing_row is None:
                conn.execute(
                    """INSERT INTO funding_observations(
                        exchange, contract_type, settlement_asset, symbol,
                        funding_time_utc_ms, funding_rate, observed_at_utc
                    ) VALUES(?,?,?,?,?,?,?)""",
                    (*key, row["funding_rate"], provenance["fetched_at_utc"]),
                )
                inserted_observations += 1
            elif not math.isclose(float(existing_row[0]), row["funding_rate"], rel_tol=0.0, abs_tol=1e-15):
                raise ValueError("same funding event key has conflicting funding_rate")
            cursor = conn.execute(
                """INSERT OR IGNORE INTO funding_row_source_links(
                    exchange, contract_type, settlement_asset, symbol,
                    funding_time_utc_ms, source_id
                ) VALUES(?,?,?,?,?,?)""",
                (*key, source_id),
            )
            inserted_links += cursor.rowcount
        conn.execute("RELEASE SAVEPOINT funding_provenance_batch")
        return {
            "source_batches_inserted": int(existing is None),
            "observations_inserted": inserted_observations,
            "source_links_inserted": inserted_links,
        }
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT funding_provenance_batch")
        conn.execute("RELEASE SAVEPOINT funding_provenance_batch")
        raise


def persist_contract_snapshot(
    conn: sqlite3.Connection,
    snapshot: Mapping[str, Any],
    *,
    raw_response: bytes | None = None,
) -> str:
    """Persist a contract snapshot without inferring normalized type or validity."""
    if not isinstance(conn, sqlite3.Connection):
        raise TypeError("conn must be an existing sqlite3.Connection")
    if not isinstance(snapshot, Mapping):
        raise ValueError("snapshot must be a mapping")
    if snapshot.get("contract_type") != "UNKNOWN":
        raise ValueError("normalized contract type must remain UNKNOWN")
    if snapshot.get("effective_from_utc") is not None or snapshot.get("effective_to_utc") is not None:
        raise ValueError("unverified validity intervals must remain NULL")
    if snapshot.get("validity_basis") != "UNKNOWN" or snapshot.get("historical_applicability_verified") is not False:
        raise ValueError("historical applicability must remain unverified")
    metadata = dict(snapshot)
    embedded_hash = metadata.pop("raw_response_sha256", None)
    embedded_length = metadata.pop("raw_response_byte_length", None)
    metadata.pop("canonical_metadata_sha256", None)
    metadata_bytes = canonical_json_bytes(metadata)
    if raw_response is not None:
        import hashlib
        digest = hashlib.sha256(raw_response).hexdigest()
        if embedded_hash != digest or embedded_length != len(raw_response):
            raise ValueError("contract snapshot raw response hash/length mismatch")
    elif embedded_hash is not None or embedded_length is not None:
        raise ValueError("raw response metadata supplied without raw response bytes")

    snapshot_id = canonical_json_sha256({
        "metadata": metadata,
        "raw_response_sha256": embedded_hash,
    })
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(
        """INSERT OR IGNORE INTO funding_contract_snapshots(
            snapshot_id, exchange, settlement, contract_name, observed_at_utc,
            raw_contract_type, normalized_contract_type, effective_from_utc,
            effective_to_utc, validity_basis, historical_applicability_verified,
            metadata_json, raw_response, raw_response_sha256, raw_response_byte_length
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            snapshot_id, snapshot.get("exchange", "gateio"), snapshot["settlement"],
            snapshot.get("contract_name"), snapshot["observed_at_utc"],
            snapshot.get("raw_contract_type"), "UNKNOWN", None, None, "UNKNOWN", 0,
            sqlite3.Binary(metadata_bytes),
            sqlite3.Binary(raw_response) if raw_response is not None else None,
            embedded_hash, embedded_length,
        ),
    )
    return snapshot_id
