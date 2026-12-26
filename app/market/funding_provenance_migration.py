"""Guarded, additive Phase F production-schema migration.

This module only operates on a caller-supplied SQLite connection. It never
opens a path, creates a database, copies files, or performs network I/O.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

MIGRATION_VERSION = 1
EXPECTED_FUNDING_COLUMNS = (
    "exchange", "contract_type", "settlement_asset", "quote_asset", "symbol",
    "raw_symbol", "funding_time_utc_ms", "legacy_timestamp_s",
    "published_at_utc", "available_at_utc", "availability_basis",
    "funding_rate", "funding_interval_ms", "mark_price", "contract_multiplier",
    "position_quantity_unit", "source_channel", "source_id", "raw_file_sha256",
    "manifest_content_sha256", "manifest_hash_scope", "ingested_at_utc",
)
EXPECTED_FUNDING_PK = (
    "exchange", "contract_type", "symbol", "funding_time_utc_ms",
)
EXPECTED_MANIFEST_COLUMNS = (
    "exchange", "symbol", "dataset", "time_window",
    "partition_quality_state", "row_count", "min_funding_time_utc_ms",
    "max_funding_time_utc_ms", "gap_count", "source_id", "raw_file_sha256",
    "manifest_body_json", "manifest_content_sha256", "manifest_hash_scope",
    "data_authenticity_verified", "audited_at_utc",
)
EXPECTED_MANIFEST_PK = ("exchange", "symbol", "dataset", "time_window")
REQUIRED_BASE_TABLES = {"funding_rates_v2", "funding_partition_manifest"}
REQUIRED_BASE_VIEW = "funding_rates_legacy_compat_view"
NEW_TABLES = {
    "funding_provenance_schema_info",
    "funding_source_batches",
    "funding_row_source_links",
    "funding_manifest_source_links",
    "funding_contract_snapshots",
}


class MigrationGuardError(RuntimeError):
    """Raised when the target does not match the explicitly supported baseline."""


def _columns_and_pk(conn: sqlite3.Connection, table: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    info = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    cols = tuple(row[1] for row in info)
    pk = tuple(row[1] for row in sorted((r for r in info if r[5]), key=lambda r: r[5]))
    return cols, pk


def _logical_digest(conn: sqlite3.Connection, table: str) -> str:
    rows = conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()
    payload = json.dumps(rows, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _baseline_snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    objects = {
        (row[0], row[1])
        for row in conn.execute(
            "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        )
    }
    tables = {name for kind, name in objects if kind == "table"}
    views = {name for kind, name in objects if kind == "view"}
    if not REQUIRED_BASE_TABLES.issubset(tables):
        raise MigrationGuardError("required baseline tables are missing")
    if REQUIRED_BASE_VIEW not in views:
        raise MigrationGuardError("required compatibility view is missing")
    indexes = {name for kind, name in objects if kind == "index"}
    required_indexes = {"uq_funding_v2_logical_key", "idx_funding_v2_symbol_time"}
    if not required_indexes.issubset(indexes):
        raise MigrationGuardError("required baseline indexes are missing")
    if tables.intersection(NEW_TABLES):
        raise MigrationGuardError("one or more migration target tables already exist")
    fcols, fpk = _columns_and_pk(conn, "funding_rates_v2")
    mcols, mpk = _columns_and_pk(conn, "funding_partition_manifest")
    if fcols != EXPECTED_FUNDING_COLUMNS or fpk != EXPECTED_FUNDING_PK:
        raise MigrationGuardError("funding_rates_v2 columns or primary key differ from the approved baseline")
    if mcols != EXPECTED_MANIFEST_COLUMNS or mpk != EXPECTED_MANIFEST_PK:
        raise MigrationGuardError("funding_partition_manifest columns or primary key differ from the approved baseline")
    funding_count = conn.execute("SELECT COUNT(*) FROM funding_rates_v2").fetchone()[0]
    manifest_count = conn.execute("SELECT COUNT(*) FROM funding_partition_manifest").fetchone()[0]
    if funding_count != 1614 or manifest_count != 3:
        raise MigrationGuardError(
            f"baseline row counts differ: funding={funding_count}, manifests={manifest_count}"
        )
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise MigrationGuardError(f"baseline integrity_check failed: {integrity}")
    if conn.execute("PRAGMA foreign_key_check").fetchall():
        raise MigrationGuardError("baseline foreign_key_check is not clean")
    return {
        "funding_count": funding_count,
        "manifest_count": manifest_count,
        "funding_digest": _logical_digest(conn, "funding_rates_v2"),
        "manifest_digest": _logical_digest(conn, "funding_partition_manifest"),
        "objects": objects,
    }


def apply_funding_provenance_migration(
    conn: sqlite3.Connection,
    *,
    applied_at_utc: str,
) -> dict[str, Any]:
    """Apply schema v1 only to the exact audited 1,614/3 baseline."""
    if not isinstance(conn, sqlite3.Connection):
        raise TypeError("conn must be an existing sqlite3.Connection")
    if conn.in_transaction:
        raise MigrationGuardError("connection already has an active transaction")
    conn.execute("PRAGMA foreign_keys = ON")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise MigrationGuardError("foreign key enforcement could not be enabled")

    before = _baseline_snapshot(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        ddl = (
            """
            CREATE TABLE funding_provenance_schema_info (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                schema_version INTEGER NOT NULL CHECK (schema_version = 1),
                applied_at_utc TEXT NOT NULL
            );

            CREATE TABLE funding_source_batches (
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
                response_sha256 TEXT NOT NULL
                    CHECK (length(response_sha256) = 64 AND response_sha256 NOT GLOB '*[^0-9a-f]*'),
                response_byte_length INTEGER NOT NULL
                    CHECK (response_byte_length > 0 AND response_byte_length <= 5242880),
                raw_response BLOB NOT NULL,
                data_authenticity_verified INTEGER NOT NULL DEFAULT 0
                    CHECK (data_authenticity_verified = 0),
                authenticity_scope TEXT NOT NULL CHECK (authenticity_scope = 'response_integrity_only'),
                CHECK (response_byte_length = length(raw_response))
            );

            CREATE TABLE funding_row_source_links (
                exchange TEXT NOT NULL,
                contract_type TEXT NOT NULL,
                symbol TEXT NOT NULL,
                funding_time_utc_ms INTEGER NOT NULL,
                source_id TEXT NOT NULL,
                PRIMARY KEY(exchange, contract_type, symbol, funding_time_utc_ms, source_id),
                FOREIGN KEY(exchange, contract_type, symbol, funding_time_utc_ms)
                    REFERENCES funding_rates_v2(exchange, contract_type, symbol, funding_time_utc_ms)
                    ON DELETE RESTRICT,
                FOREIGN KEY(source_id) REFERENCES funding_source_batches(source_id)
                    ON DELETE RESTRICT
            );

            CREATE TABLE funding_manifest_source_links (
                exchange TEXT NOT NULL,
                symbol TEXT NOT NULL,
                dataset TEXT NOT NULL,
                time_window TEXT NOT NULL,
                source_id TEXT NOT NULL,
                PRIMARY KEY(exchange, symbol, dataset, time_window, source_id),
                FOREIGN KEY(exchange, symbol, dataset, time_window)
                    REFERENCES funding_partition_manifest(exchange, symbol, dataset, time_window)
                    ON DELETE RESTRICT,
                FOREIGN KEY(source_id) REFERENCES funding_source_batches(source_id)
                    ON DELETE RESTRICT
            );

            CREATE TABLE funding_contract_snapshots (
                snapshot_id TEXT PRIMARY KEY,
                exchange TEXT NOT NULL,
                settlement TEXT NOT NULL,
                contract_name TEXT,
                observed_at_utc TEXT NOT NULL,
                raw_contract_type TEXT,
                normalized_contract_type TEXT NOT NULL DEFAULT 'UNKNOWN'
                    CHECK (normalized_contract_type = 'UNKNOWN'),
                effective_from_utc TEXT CHECK (effective_from_utc IS NULL),
                effective_to_utc TEXT CHECK (effective_to_utc IS NULL),
                validity_basis TEXT NOT NULL DEFAULT 'UNKNOWN'
                    CHECK (validity_basis = 'UNKNOWN'),
                historical_applicability_verified INTEGER NOT NULL DEFAULT 0
                    CHECK (historical_applicability_verified = 0),
                metadata_json BLOB NOT NULL,
                raw_response BLOB,
                raw_response_sha256 TEXT,
                raw_response_byte_length INTEGER,
                CHECK (
                    (raw_response IS NULL AND raw_response_sha256 IS NULL AND raw_response_byte_length IS NULL)
                    OR
                    (raw_response IS NOT NULL
                     AND raw_response_sha256 IS NOT NULL
                     AND length(raw_response_sha256) = 64
                     AND raw_response_sha256 NOT GLOB '*[^0-9a-f]*'
                     AND raw_response_byte_length IS NOT NULL
                     AND raw_response_byte_length > 0
                     AND raw_response_byte_length = length(raw_response)
                     AND raw_response_byte_length <= 5242880)
                )
            );
            """
        )
        # sqlite3.Connection.executescript() implicitly commits an open
        # transaction. Execute each DDL statement individually so rollback
        # remains effective for the whole migration.
        for statement in ddl.split(";"):
            if statement.strip():
                conn.execute(statement)
        conn.execute(
            """INSERT INTO funding_provenance_schema_info(
                singleton, schema_version, applied_at_utc
            ) VALUES(1, ?, ?)""",
            (MIGRATION_VERSION, applied_at_utc),
        )

        after_funding = _logical_digest(conn, "funding_rates_v2")
        after_manifest = _logical_digest(conn, "funding_partition_manifest")
        if after_funding != before["funding_digest"] or after_manifest != before["manifest_digest"]:
            raise MigrationGuardError("migration changed existing funding or manifest rows")
        if conn.execute("PRAGMA foreign_key_check").fetchall():
            raise MigrationGuardError("post-migration foreign_key_check failed")
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise MigrationGuardError("post-migration integrity_check failed")
        fk_funding = conn.execute("PRAGMA foreign_key_list(funding_row_source_links)").fetchall()
        fk_manifest = conn.execute("PRAGMA foreign_key_list(funding_manifest_source_links)").fetchall()
        # PRAGMA foreign_key_list emits one row per mapped column:
        # four rows for the composite event/manifest FK plus one source_id FK.
        if len(fk_funding) != 5 or len(fk_manifest) != 5:
            raise MigrationGuardError("expected composite parent FK plus source_id FK on each link table")
        conn.commit()
        return {
            "schema_version": MIGRATION_VERSION,
            "funding_rows_preserved": before["funding_count"],
            "manifest_rows_preserved": before["manifest_count"],
            "funding_digest": before["funding_digest"],
            "manifest_digest": before["manifest_digest"],
            "integrity_check": "ok",
            "foreign_key_check": "clean",
            "created_tables": sorted(NEW_TABLES),
        }
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
