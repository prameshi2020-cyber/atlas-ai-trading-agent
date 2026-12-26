"""Persistence adapter for the migrated Phase F funding_rates_v2 schema.

This adapter never opens a database path or performs network I/O. Callers must
supply an already-open connection to a database that has completed schema v1.
"""
from __future__ import annotations

import hashlib
import sqlite3
from typing import Any, Mapping, Sequence

from app.market.funding_provenance import canonical_json_bytes, canonical_json_sha256
from app.market.funding_provenance_store import _validate_batch

SCHEMA_VERSION = 1
MAX_BATCH_BYTES = 5 * 1024 * 1024
MAX_RUN_BYTES = 50 * 1024 * 1024
DATASET = "funding_rates_v2"


class ProductionProvenanceStoreError(RuntimeError):
    """Raised when the supplied DB or batch cannot be safely persisted."""


def _require_schema_v1(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT schema_version FROM funding_provenance_schema_info WHERE singleton=1"
    ).fetchone()
    if row is None or row[0] != SCHEMA_VERSION:
        raise ProductionProvenanceStoreError(
            "Phase F production provenance schema v1 is not initialized"
        )
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ProductionProvenanceStoreError(
            "SQLite foreign-key enforcement must be enabled on this connection"
        )


def _insert_one(
    conn: sqlite3.Connection,
    provenance: Mapping[str, Any],
    raw: bytes,
    records: list[dict[str, Any]],
) -> dict[str, int]:
    digest = hashlib.sha256(raw).hexdigest()
    if digest != provenance["response_sha256"] or len(raw) != provenance["response_byte_length"]:
        raise ProductionProvenanceStoreError("raw response digest or byte length mismatch")

    source_id = str(provenance["source_id"])
    existing_batch = conn.execute(
        """SELECT exchange,dataset,symbol,settlement,endpoint,requested_from,
                  requested_to,fetched_at_utc,source_channel,response_sha256,
                  response_byte_length,raw_response,authenticity_scope
           FROM funding_source_batches WHERE source_id=?""",
        (source_id,),
    ).fetchone()
    expected_batch = (
        provenance["exchange"], provenance["dataset"], provenance["symbol"],
        provenance["settlement"], provenance["endpoint"], provenance["requested_from"],
        provenance["requested_to"], provenance["fetched_at_utc"], provenance["source_channel"],
        digest, len(raw), raw, provenance["authenticity_scope"],
    )
    batches_inserted = 0
    if existing_batch is None:
        conn.execute(
            """INSERT INTO funding_source_batches(
                source_id,exchange,dataset,symbol,settlement,endpoint,
                requested_from,requested_to,fetched_at_utc,source_channel,
                response_sha256,response_byte_length,raw_response,
                data_authenticity_verified,authenticity_scope
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                source_id, provenance["exchange"], provenance["dataset"],
                provenance["symbol"], provenance["settlement"], provenance["endpoint"],
                provenance["requested_from"], provenance["requested_to"],
                provenance["fetched_at_utc"], provenance["source_channel"],
                digest, len(raw), sqlite3.Binary(raw), 0, provenance["authenticity_scope"],
            ),
        )
        batches_inserted = 1
    else:
        stored = tuple(bytes(v) if isinstance(v, (bytes, bytearray, memoryview)) else v for v in existing_batch)
        if stored != expected_batch:
            raise ProductionProvenanceStoreError(
                "source_id already exists with different metadata or raw response bytes"
            )

    observations_inserted = 0
    source_links_inserted = 0
    manifest_links_inserted = 0
    settlement_asset = str(provenance["settlement"]).strip().upper()
    exchange = str(provenance["exchange"])
    fetched_at = str(provenance["fetched_at_utc"])

    for record in records:
        timestamp_s = int(record["timestamp"])
        timestamp_ms = timestamp_s * 1000
        symbol = str(record["symbol"]).strip().upper()
        event_key = (exchange, "UNKNOWN", symbol, timestamp_ms)
        current = conn.execute(
            """SELECT funding_rate FROM funding_rates_v2
               WHERE exchange=? AND contract_type=? AND symbol=? AND funding_time_utc_ms=?""",
            event_key,
        ).fetchone()
        if current is None:
            conn.execute(
                """INSERT INTO funding_rates_v2(
                    exchange,contract_type,settlement_asset,quote_asset,symbol,raw_symbol,
                    funding_time_utc_ms,legacy_timestamp_s,published_at_utc,available_at_utc,
                    availability_basis,funding_rate,funding_interval_ms,mark_price,
                    contract_multiplier,position_quantity_unit,source_channel,source_id,
                    raw_file_sha256,manifest_content_sha256,manifest_hash_scope,ingested_at_utc
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    exchange, "UNKNOWN", settlement_asset, None, symbol, None,
                    timestamp_ms, timestamp_s, None, None, "UNKNOWN",
                    float(record["funding_rate"]), None, None, None, None,
                    str(provenance["source_channel"]), None, None, None,
                    "manifest_body_integrity_only", fetched_at,
                ),
            )
            observations_inserted += 1
        else:
            existing_rate = float(current[0])
            incoming_rate = float(record["funding_rate"])
            if abs(existing_rate - incoming_rate) > 1e-15:
                raise ProductionProvenanceStoreError(
                    "existing funding event has a conflicting funding_rate"
                )

        cursor = conn.execute(
            """INSERT OR IGNORE INTO funding_row_source_links(
                exchange,contract_type,symbol,funding_time_utc_ms,source_id
            ) VALUES(?,?,?,?,?)""",
            (*event_key, source_id),
        )
        source_links_inserted += cursor.rowcount

        manifest_rows = conn.execute(
            """SELECT exchange,symbol,dataset,time_window
               FROM funding_partition_manifest
               WHERE exchange=? AND symbol=? AND dataset=?""",
            (exchange, symbol, DATASET),
        ).fetchall()
        for manifest in manifest_rows:
            window = str(manifest[3]).split("/")
            if len(window) != 2:
                raise ProductionProvenanceStoreError(
                    f"invalid manifest time_window for {symbol}: {manifest[3]!r}"
                )
            try:
                start_s, end_s = int(window[0]), int(window[1])
            except ValueError as exc:
                raise ProductionProvenanceStoreError(
                    f"non-integer manifest time_window for {symbol}: {manifest[3]!r}"
                ) from exc
            if start_s <= timestamp_s <= end_s:
                cursor = conn.execute(
                    """INSERT OR IGNORE INTO funding_manifest_source_links(
                        exchange,symbol,dataset,time_window,source_id
                    ) VALUES(?,?,?,?,?)""",
                    (*manifest, source_id),
                )
                manifest_links_inserted += cursor.rowcount

    stored_response = conn.execute(
        "SELECT response_sha256,response_byte_length,raw_response "
        "FROM funding_source_batches WHERE source_id=?",
        (source_id,),
    ).fetchone()
    if (
        stored_response is None
        or stored_response[0] != digest
        or stored_response[1] != len(raw)
        or bytes(stored_response[2]) != raw
        or hashlib.sha256(bytes(stored_response[2])).hexdigest() != digest
    ):
        raise ProductionProvenanceStoreError("raw response read-back verification failed")

    return {
        "source_batches_inserted": batches_inserted,
        "observations_inserted": observations_inserted,
        "source_links_inserted": source_links_inserted,
        "manifest_links_inserted": manifest_links_inserted,
    }


def persist_funding_batches_v2(
    conn: sqlite3.Connection,
    batches: Sequence[Mapping[str, Any]],
) -> dict[str, int]:
    """Atomically persist a bounded set of raw batches into the v2 schema.

    Each raw response is validated against its provenance envelope and
    normalized records before any write. The whole run rolls back if any batch
    conflicts or any FK/constraint/read-back check fails.
    """
    if not isinstance(conn, sqlite3.Connection):
        raise TypeError("conn must be an existing sqlite3.Connection")
    if not isinstance(batches, Sequence) or isinstance(batches, (str, bytes, bytearray)):
        raise ValueError("batches must be a sequence of batch mappings")

    prepared: list[tuple[dict[str, Any], bytes, list[dict[str, Any]]]] = []
    total_bytes = 0
    for batch in batches:
        if not isinstance(batch, Mapping):
            raise ValueError("each batch must be a mapping")
        raw_candidate = batch.get("raw_response")
        if not isinstance(raw_candidate, bytes) or not raw_candidate:
            raise ValueError("batch.raw_response must be non-empty bytes")
        if len(raw_candidate) > MAX_BATCH_BYTES:
            raise ValueError(f"raw response exceeds {MAX_BATCH_BYTES} byte per-batch limit")
        total_bytes += len(raw_candidate)
        if total_bytes > MAX_RUN_BYTES:
            raise ValueError(f"raw responses exceed {MAX_RUN_BYTES} byte per-run limit")
        provenance, raw, records = _validate_batch(batch)
        prepared.append((provenance, raw, records))

    if not prepared:
        return {
            "source_batches_inserted": 0,
            "observations_inserted": 0,
            "source_links_inserted": 0,
            "manifest_links_inserted": 0,
        }

    conn.execute("PRAGMA foreign_keys=ON")
    _require_schema_v1(conn)
    conn.execute("SAVEPOINT funding_provenance_v2_run")
    totals = {
        "source_batches_inserted": 0,
        "observations_inserted": 0,
        "source_links_inserted": 0,
        "manifest_links_inserted": 0,
    }
    try:
        for provenance, raw, records in prepared:
            result = _insert_one(conn, provenance, raw, records)
            for key, value in result.items():
                totals[key] += value
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise ProductionProvenanceStoreError(
                f"foreign-key validation failed with {len(violations)} violation(s)"
            )
        conn.execute("RELEASE SAVEPOINT funding_provenance_v2_run")
        return totals
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT funding_provenance_v2_run")
        conn.execute("RELEASE SAVEPOINT funding_provenance_v2_run")
        raise



def persist_contract_snapshot_v2(
    conn: sqlite3.Connection,
    snapshot: Mapping[str, Any],
    *,
    raw_response: bytes | None = None,
) -> str:
    """Persist a contract snapshot without inferring type or historical validity."""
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
    if not snapshot.get("settlement") or not snapshot.get("observed_at_utc"):
        raise ValueError("snapshot settlement and observed_at_utc are required")

    metadata = dict(snapshot)
    embedded_hash = metadata.pop("raw_response_sha256", None)
    embedded_length = metadata.pop("raw_response_byte_length", None)
    metadata.pop("canonical_metadata_sha256", None)
    metadata_bytes = canonical_json_bytes(metadata)

    if raw_response is not None:
        if not isinstance(raw_response, bytes) or not raw_response:
            raise ValueError("raw_response must be non-empty bytes")
        if len(raw_response) > MAX_BATCH_BYTES:
            raise ValueError("contract snapshot raw response exceeds 5 MiB limit")
        digest = hashlib.sha256(raw_response).hexdigest()
        if embedded_hash != digest or embedded_length != len(raw_response):
            raise ValueError("contract snapshot raw response hash/length mismatch")
    elif embedded_hash is not None or embedded_length is not None:
        raise ValueError("raw response metadata supplied without raw response bytes")

    snapshot_id = canonical_json_sha256({
        "metadata": metadata,
        "raw_response_sha256": embedded_hash,
    })
    conn.execute("PRAGMA foreign_keys=ON")
    _require_schema_v1(conn)
    conn.execute("SAVEPOINT funding_contract_snapshot_v2")
    try:
        conn.execute(
            """INSERT OR IGNORE INTO funding_contract_snapshots(
                snapshot_id,exchange,settlement,contract_name,observed_at_utc,
                raw_contract_type,normalized_contract_type,effective_from_utc,
                effective_to_utc,validity_basis,historical_applicability_verified,
                metadata_json,raw_response,raw_response_sha256,raw_response_byte_length
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                snapshot_id, snapshot.get("exchange", "gateio"),
                str(snapshot["settlement"]), snapshot.get("contract_name"),
                str(snapshot["observed_at_utc"]), snapshot.get("raw_contract_type"),
                "UNKNOWN", None, None, "UNKNOWN", 0,
                sqlite3.Binary(metadata_bytes),
                sqlite3.Binary(raw_response) if raw_response is not None else None,
                embedded_hash, embedded_length,
            ),
        )
        stored = conn.execute(
            """SELECT exchange,settlement,contract_name,observed_at_utc,
                      raw_contract_type,normalized_contract_type,effective_from_utc,
                      effective_to_utc,validity_basis,historical_applicability_verified,
                      metadata_json,raw_response,raw_response_sha256,raw_response_byte_length
               FROM funding_contract_snapshots WHERE snapshot_id=?""",
            (snapshot_id,),
        ).fetchone()
        expected = (
            snapshot.get("exchange", "gateio"), str(snapshot["settlement"]),
            snapshot.get("contract_name"), str(snapshot["observed_at_utc"]),
            snapshot.get("raw_contract_type"), "UNKNOWN", None, None, "UNKNOWN", 0,
            metadata_bytes, raw_response, embedded_hash, embedded_length,
        )
        normalized_stored = tuple(
            bytes(value) if isinstance(value, (bytes, bytearray, memoryview)) else value
            for value in stored
        ) if stored is not None else None
        if normalized_stored != expected:
            raise ProductionProvenanceStoreError(
                "contract snapshot id already exists with different metadata or raw bytes"
            )
        if raw_response is not None:
            if (
                hashlib.sha256(bytes(stored[11])).hexdigest() != embedded_hash
                or bytes(stored[11]) != raw_response
                or stored[13] != len(raw_response)
            ):
                raise ProductionProvenanceStoreError(
                    "contract snapshot raw response read-back verification failed"
                )
        conn.execute("RELEASE SAVEPOINT funding_contract_snapshot_v2")
        return snapshot_id
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT funding_contract_snapshot_v2")
        conn.execute("RELEASE SAVEPOINT funding_contract_snapshot_v2")
        raise
