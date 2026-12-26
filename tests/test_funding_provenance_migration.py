from pathlib import Path
import shutil
import sqlite3

import pytest

from app.market.funding_provenance_migration import (
    MigrationGuardError,
    apply_funding_provenance_migration,
)


SOURCE = Path(r"E:\ATLAS\data\derivatives\funding_history_v2.sqlite")


def clone_shadow_to(path: Path) -> None:
    if not SOURCE.is_file():
        pytest.skip("local audited Shadow DB is not available")
    src = sqlite3.connect(f"file:{SOURCE.as_posix()}?mode=ro", uri=True)
    dst = sqlite3.connect(path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def logical_counts(conn):
    return (
        conn.execute("SELECT COUNT(*) FROM funding_rates_v2").fetchone()[0],
        conn.execute("SELECT COUNT(*) FROM funding_partition_manifest").fetchone()[0],
    )


def test_migration_runner_applies_to_disposable_exact_shadow_copy(tmp_path):
    target = tmp_path / "shadow-copy.sqlite"
    clone_shadow_to(target)
    conn = sqlite3.connect(target)
    try:
        result = apply_funding_provenance_migration(
            conn, applied_at_utc="2026-12-24T00:00:00+00:00"
        )
        assert result["funding_rows_preserved"] == 1614
        assert result["manifest_rows_preserved"] == 3
        assert result["integrity_check"] == "ok"
        assert result["foreign_key_check"] == "clean"
        assert logical_counts(conn) == (1614, 3)
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        assert {
            "funding_provenance_schema_info", "funding_source_batches",
            "funding_row_source_links", "funding_manifest_source_links",
            "funding_contract_snapshots",
        } <= tables
        assert conn.execute(
            "SELECT schema_version FROM funding_provenance_schema_info"
        ).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM funding_row_source_links").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM funding_manifest_source_links").fetchone()[0] == 0
    finally:
        conn.close()


def test_migration_rejects_non_baseline_row_counts_without_changes(tmp_path):
    target = tmp_path / "wrong-count.sqlite"
    clone_shadow_to(target)
    conn = sqlite3.connect(target)
    try:
        conn.execute("DELETE FROM funding_rates_v2 WHERE rowid IN (SELECT rowid FROM funding_rates_v2 LIMIT 1)")
        conn.commit()
        before_tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        with pytest.raises(MigrationGuardError, match="row counts differ"):
            apply_funding_provenance_migration(
                conn, applied_at_utc="2026-12-24T00:00:00+00:00"
            )
        after_tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert before_tables == after_tables
        assert logical_counts(conn)[0] == 1613
    finally:
        conn.close()


def test_migration_rejects_unexpected_existing_target_table(tmp_path):
    target = tmp_path / "preexisting.sqlite"
    clone_shadow_to(target)
    conn = sqlite3.connect(target)
    try:
        conn.execute("CREATE TABLE funding_source_batches (sentinel INTEGER)")
        conn.commit()
        with pytest.raises(MigrationGuardError, match="already exist"):
            apply_funding_provenance_migration(
                conn, applied_at_utc="2026-12-24T00:00:00+00:00"
            )
        assert conn.execute("SELECT COUNT(*) FROM funding_source_batches").fetchone()[0] == 0
    finally:
        conn.close()


def test_backup_restore_round_trip_preserves_pre_migration_database(tmp_path):
    target = tmp_path / "shadow-copy.sqlite"
    backup = tmp_path / "pre-migration-backup.sqlite"
    restored = tmp_path / "restored.sqlite"
    clone_shadow_to(target)

    source_conn = sqlite3.connect(target)
    backup_conn = sqlite3.connect(backup)
    try:
        source_conn.backup(backup_conn)
    finally:
        backup_conn.close()
        source_conn.close()

    conn = sqlite3.connect(target)
    try:
        apply_funding_provenance_migration(
            conn, applied_at_utc="2026-12-24T00:00:00+00:00"
        )
    finally:
        conn.close()

    backup_conn = sqlite3.connect(backup)
    restored_conn = sqlite3.connect(restored)
    try:
        backup_conn.backup(restored_conn)
        assert logical_counts(restored_conn) == (1614, 3)
        assert restored_conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        tables = {
            r[0] for r in restored_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "funding_source_batches" not in tables
        assert "funding_provenance_schema_info" not in tables
    finally:
        restored_conn.close()
        backup_conn.close()


def test_migration_rejects_active_transaction(tmp_path):
    target = tmp_path / "shadow-copy.sqlite"
    clone_shadow_to(target)
    conn = sqlite3.connect(target)
    try:
        conn.execute("BEGIN")
        with pytest.raises(MigrationGuardError, match="active transaction"):
            apply_funding_provenance_migration(
                conn, applied_at_utc="2026-12-24T00:00:00+00:00"
            )
        conn.rollback()
    finally:
        conn.close()


def test_postcondition_failure_rolls_back_all_migration_ddl(tmp_path, monkeypatch):
    import app.market.funding_provenance_migration as migration

    target = tmp_path / "shadow-copy.sqlite"
    clone_shadow_to(target)
    conn = sqlite3.connect(target)
    try:
        original_digest = migration._logical_digest
        calls = {"n": 0}

        def injected_digest(connection, table):
            calls["n"] += 1
            if calls["n"] == 3:
                return "injected-mismatch"
            return original_digest(connection, table)

        monkeypatch.setattr(migration, "_logical_digest", injected_digest)
        with pytest.raises(MigrationGuardError, match="changed existing"):
            migration.apply_funding_provenance_migration(
                conn, applied_at_utc="2026-12-24T00:00:00+00:00"
            )
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert not (migration.NEW_TABLES & tables)
        assert logical_counts(conn) == (1614, 3)
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()



def test_migrated_schema_enforces_batch_limits_hash_shape_and_link_restrict(tmp_path):
    import hashlib

    target = tmp_path / "shadow-copy.sqlite"
    clone_shadow_to(target)
    conn = sqlite3.connect(target)
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        apply_funding_provenance_migration(
            conn, applied_at_utc="2026-12-24T00:00:00+00:00"
        )
        event = conn.execute(
            "SELECT exchange,contract_type,symbol,funding_time_utc_ms "
            "FROM funding_rates_v2 LIMIT 1"
        ).fetchone()
        manifest = conn.execute(
            "SELECT exchange,symbol,dataset,time_window "
            "FROM funding_partition_manifest LIMIT 1"
        ).fetchone()

        def insert_batch(source_id, raw):
            conn.execute(
                """INSERT INTO funding_source_batches(
                    source_id,exchange,dataset,symbol,settlement,endpoint,
                    fetched_at_utc,source_channel,response_sha256,
                    response_byte_length,raw_response,authenticity_scope
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    source_id, "gateio", "funding_rate", event[2], "usdt",
                    "/audit", "2026-12-24T00:00:00+00:00", "test",
                    hashlib.sha256(raw).hexdigest(), len(raw), raw,
                    "response_integrity_only",
                ),
            )

        insert_batch("audit-source-a", b'{"a":1}')
        insert_batch("audit-source-b", b'{ "a": 1 }')
        conn.execute(
            "INSERT INTO funding_row_source_links VALUES(?,?,?,?,?)",
            (*event, "audit-source-a"),
        )
        conn.execute(
            "INSERT INTO funding_row_source_links VALUES(?,?,?,?,?)",
            (*event, "audit-source-b"),
        )
        conn.execute(
            "INSERT INTO funding_manifest_source_links VALUES(?,?,?,?,?)",
            (*manifest, "audit-source-a"),
        )
        conn.commit()

        assert conn.execute(
            "SELECT COUNT(*) FROM funding_row_source_links"
        ).fetchone()[0] == 2
        assert conn.execute(
            "SELECT COUNT(*) FROM funding_manifest_source_links"
        ).fetchone()[0] == 1

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "DELETE FROM funding_source_batches WHERE source_id='audit-source-a'"
            )
        conn.rollback()

        with pytest.raises(sqlite3.IntegrityError):
            insert_batch("audit-oversize", b"x" * (5 * 1024 * 1024 + 1))
        conn.rollback()

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """INSERT INTO funding_row_source_links
                   VALUES('missing','UNKNOWN','MISSING',1,'audit-source-a')"""
            )
        conn.rollback()

        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_contract_snapshot_requires_complete_raw_response_metadata(tmp_path):
    target = tmp_path / "shadow-copy.sqlite"
    clone_shadow_to(target)
    conn = sqlite3.connect(target)
    try:
        apply_funding_provenance_migration(
            conn, applied_at_utc="2026-12-24T00:00:00+00:00"
        )
        base = (
            "snapshot-bad", "gateio", "usdt", "2026-12-24T00:00:00+00:00",
            "UNKNOWN", "UNKNOWN", 0, b"{}", b"abc", 3,
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """INSERT INTO funding_contract_snapshots(
                    snapshot_id,exchange,settlement,observed_at_utc,
                    normalized_contract_type,validity_basis,
                    historical_applicability_verified,metadata_json,
                    raw_response,raw_response_byte_length
                ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                base,
            )
        conn.rollback()

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """INSERT INTO funding_contract_snapshots(
                    snapshot_id,exchange,settlement,observed_at_utc,
                    normalized_contract_type,validity_basis,
                    historical_applicability_verified,metadata_json,
                    raw_response,raw_response_sha256,raw_response_byte_length
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (*base[:8], b"abc", "Z" * 64, 3),
            )
        conn.rollback()
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()



def test_isolated_prototype_store_refuses_migrated_production_schema(tmp_path):
    from app.market.funding_provenance_store import initialize_provenance_store

    target = tmp_path / "shadow-copy.sqlite"
    clone_shadow_to(target)
    conn = sqlite3.connect(target)
    try:
        apply_funding_provenance_migration(
            conn, applied_at_utc="2026-12-24T00:00:00+00:00"
        )
        with pytest.raises(RuntimeError, match="production Phase F schema"):
            initialize_provenance_store(conn)
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "funding_observations" not in tables
        assert "provenance_schema_info" not in tables
    finally:
        conn.close()
