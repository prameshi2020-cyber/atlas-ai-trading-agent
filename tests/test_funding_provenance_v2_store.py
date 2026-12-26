from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pytest

from app.market.funding_provenance import (
    build_contract_snapshot,
    build_funding_source_provenance,
)
from app.market.funding_provenance_migration import apply_funding_provenance_migration
from app.market.funding_provenance_audit import audit_funding_provenance_v1
from app.market.funding_provenance_v2_store import (
    ProductionProvenanceStoreError,
    persist_contract_snapshot_v2,
    persist_funding_batches_v2,
)

from pathlib import Path


SOURCE = Path(r"E:\ATLAS\data\derivatives\funding_history_v2.sqlite")


def clone_migrated_shadow(path: Path) -> sqlite3.Connection:
    source = sqlite3.connect(f"file:{SOURCE.as_posix()}?mode=ro", uri=True)
    conn = sqlite3.connect(path)
    try:
        source.backup(conn)
    finally:
        source.close()
    apply_funding_provenance_migration(
        conn, applied_at_utc="2026-12-24T00:00:00+00:00"
    )
    return conn


def make_batch(stamp: int, rate: float, fetched_at: datetime, *, raw=None):
    raw = raw if raw is not None else json.dumps(
        [{"t": stamp, "r": str(rate)}], separators=(",", ":")
    ).encode()
    provenance = build_funding_source_provenance(
        symbol="BTCUSDT",
        settlement="usdt",
        endpoint="/futures/usdt/funding_rate",
        requested_from=stamp,
        requested_to=stamp,
        fetched_at=fetched_at,
        raw_response=raw,
    )
    return {
        "provenance": provenance,
        "request_params": {"contract": "BTC_USDT"},
        "raw_response": raw,
        "records": [{
            "symbol": "BTCUSDT",
            "timestamp": stamp,
            "funding_rate": rate,
            "fetched_at": fetched_at.isoformat(),
        }],
    }


@pytest.fixture
def migrated_db(tmp_path):
    conn = clone_migrated_shadow(tmp_path / "shadow-migrated.sqlite")
    yield conn
    conn.close()


def find_manifest_event(conn):
    manifests = conn.execute(
        """SELECT exchange,symbol,dataset,time_window
           FROM funding_partition_manifest WHERE symbol='BTCUSDT'"""
    ).fetchall()
    for exchange, symbol, dataset, window in manifests:
        start, end = map(int, window.split("/"))
        row = conn.execute(
            """SELECT exchange,contract_type,symbol,funding_time_utc_ms,funding_rate
               FROM funding_rates_v2
               WHERE exchange=? AND symbol=?
                 AND funding_time_utc_ms BETWEEN ? AND ?
               ORDER BY funding_time_utc_ms LIMIT 1""",
            (exchange, symbol, start * 1000, end * 1000),
        ).fetchone()
        if row:
            return row, (exchange, symbol, dataset, window)
    raise AssertionError("no funding event was found inside the BTCUSDT manifest window")


def test_v2_adapter_links_existing_event_to_multiple_raw_batches_and_manifest(migrated_db):
    event, manifest = find_manifest_event(migrated_db)
    stamp = event[3] // 1000
    rate = float(event[4])
    t0 = datetime(2026, 12, 24, tzinfo=timezone.utc)
    first = make_batch(stamp, rate, t0)
    second_raw = json.dumps(
        [{"t": stamp, "r": str(rate)}], indent=1
    ).encode()
    second = make_batch(stamp, rate, t0 + timedelta(minutes=1), raw=second_raw)

    before_rows = migrated_db.execute(
        "SELECT COUNT(*) FROM funding_rates_v2"
    ).fetchone()[0]
    result = persist_funding_batches_v2(migrated_db, [first, second])

    assert result == {
        "source_batches_inserted": 2,
        "observations_inserted": 0,
        "source_links_inserted": 2,
        "manifest_links_inserted": 2,
    }
    assert migrated_db.execute(
        "SELECT COUNT(*) FROM funding_rates_v2"
    ).fetchone()[0] == before_rows
    assert migrated_db.execute(
        "SELECT COUNT(*) FROM funding_row_source_links"
    ).fetchone()[0] == 2
    assert migrated_db.execute(
        "SELECT COUNT(*) FROM funding_manifest_source_links"
    ).fetchone()[0] == 2
    assert migrated_db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_v2_adapter_inserts_new_event_with_unknown_availability_and_atomic_links(migrated_db):
    manifest = migrated_db.execute(
        """SELECT exchange,symbol,dataset,time_window
           FROM funding_partition_manifest WHERE symbol='BTCUSDT'"""
    ).fetchone()
    start, end = map(int, manifest[3].split("/"))
    stamp = start + 1
    exists = migrated_db.execute(
        """SELECT 1 FROM funding_rates_v2
           WHERE exchange=? AND contract_type='UNKNOWN' AND symbol=?
             AND funding_time_utc_ms=?""",
        (manifest[0], manifest[1], stamp * 1000),
    ).fetchone()
    assert exists is None

    batch = make_batch(
        stamp, 0.000123,
        datetime(2026, 12, 24, 1, tzinfo=timezone.utc),
    )
    before = migrated_db.execute(
        "SELECT COUNT(*) FROM funding_rates_v2"
    ).fetchone()[0]
    result = persist_funding_batches_v2(migrated_db, [batch])

    assert result["observations_inserted"] == 1
    assert result["source_batches_inserted"] == 1
    assert result["source_links_inserted"] == 1
    assert result["manifest_links_inserted"] == 1
    assert migrated_db.execute(
        "SELECT COUNT(*) FROM funding_rates_v2"
    ).fetchone()[0] == before + 1
    row = migrated_db.execute(
        """SELECT contract_type,settlement_asset,quote_asset,availability_basis,
                  published_at_utc,available_at_utc,funding_rate
           FROM funding_rates_v2 WHERE symbol='BTCUSDT' AND funding_time_utc_ms=?""",
        (stamp * 1000,),
    ).fetchone()
    assert row == ("UNKNOWN", "USDT", None, "UNKNOWN", None, None, 0.000123)


def test_v2_adapter_conflicting_existing_event_rolls_back_entire_run(migrated_db):
    event, _ = find_manifest_event(migrated_db)
    stamp = event[3] // 1000
    conflicting = make_batch(
        stamp, float(event[4]) + 0.001,
        datetime(2026, 12, 24, 2, tzinfo=timezone.utc),
    )
    before = (
        migrated_db.execute("SELECT COUNT(*) FROM funding_source_batches").fetchone()[0],
        migrated_db.execute("SELECT COUNT(*) FROM funding_rates_v2").fetchone()[0],
        migrated_db.execute("SELECT COUNT(*) FROM funding_row_source_links").fetchone()[0],
    )
    with pytest.raises(ProductionProvenanceStoreError, match="conflicting"):
        persist_funding_batches_v2(migrated_db, [conflicting])
    after = (
        migrated_db.execute("SELECT COUNT(*) FROM funding_source_batches").fetchone()[0],
        migrated_db.execute("SELECT COUNT(*) FROM funding_rates_v2").fetchone()[0],
        migrated_db.execute("SELECT COUNT(*) FROM funding_row_source_links").fetchone()[0],
    )
    assert after == before


def test_v2_adapter_rejects_oversize_batch_before_any_write(migrated_db):
    stamp = 1_780_000_000
    raw = b"[]" + b" " * (5 * 1024 * 1024)
    fetched = datetime(2026, 12, 24, 3, tzinfo=timezone.utc)
    provenance = build_funding_source_provenance(
        symbol="BTCUSDT", settlement="usdt",
        endpoint="/futures/usdt/funding_rate",
        requested_from=stamp, requested_to=stamp,
        fetched_at=fetched, raw_response=raw,
    )
    batch = {"provenance": provenance, "raw_response": raw, "records": []}
    with pytest.raises(ValueError, match="per-batch limit"):
        persist_funding_batches_v2(migrated_db, [batch])
    assert migrated_db.execute(
        "SELECT COUNT(*) FROM funding_source_batches"
    ).fetchone()[0] == 0


def test_v2_adapter_requires_migrated_schema(migrated_db):
    conn = sqlite3.connect(":memory:")
    try:
        batch = make_batch(
            1_780_000_000, 0.0001,
            datetime(2026, 12, 24, 4, tzinfo=timezone.utc),
        )
        with pytest.raises(sqlite3.OperationalError):
            persist_funding_batches_v2(conn, [batch])
    finally:
        conn.close()



def test_v2_adapter_rolls_back_earlier_batches_when_later_batch_conflicts(migrated_db):
    event, manifest = find_manifest_event(migrated_db)
    start, end = map(int, manifest[3].split("/"))
    new_stamp = start + 2
    first = make_batch(
        new_stamp, 0.000321,
        datetime(2026, 12, 24, 5, tzinfo=timezone.utc),
    )
    second = make_batch(
        event[3] // 1000, float(event[4]) + 0.002,
        datetime(2026, 12, 24, 6, tzinfo=timezone.utc),
    )
    before = (
        migrated_db.execute("SELECT COUNT(*) FROM funding_source_batches").fetchone()[0],
        migrated_db.execute("SELECT COUNT(*) FROM funding_rates_v2").fetchone()[0],
        migrated_db.execute("SELECT COUNT(*) FROM funding_row_source_links").fetchone()[0],
    )
    with pytest.raises(ProductionProvenanceStoreError, match="conflicting"):
        persist_funding_batches_v2(migrated_db, [first, second])
    after = (
        migrated_db.execute("SELECT COUNT(*) FROM funding_source_batches").fetchone()[0],
        migrated_db.execute("SELECT COUNT(*) FROM funding_rates_v2").fetchone()[0],
        migrated_db.execute("SELECT COUNT(*) FROM funding_row_source_links").fetchone()[0],
    )
    assert after == before


def test_v2_adapter_enforces_50_mib_aggregate_cap_before_writes(migrated_db):
    max_batch = 5 * 1024 * 1024
    raw = b"[]" + b" " * (max_batch - 2)
    batches = []
    base_time = datetime(2026, 12, 24, 7, tzinfo=timezone.utc)
    for index in range(11):
        fetched = base_time + timedelta(minutes=index)
        provenance = build_funding_source_provenance(
            symbol="BTCUSDT", settlement="usdt",
            endpoint="/futures/usdt/funding_rate",
            requested_from=None, requested_to=None,
            fetched_at=fetched, raw_response=raw,
        )
        batches.append({
            "provenance": provenance,
            "raw_response": raw,
            "records": [],
        })
    with pytest.raises(ValueError, match="per-run limit"):
        persist_funding_batches_v2(migrated_db, batches)
    assert migrated_db.execute(
        "SELECT COUNT(*) FROM funding_source_batches"
    ).fetchone()[0] == 0



def test_v2_contract_snapshot_is_idempotent_and_preserves_unknown_semantics(migrated_db):
    raw = b'{"name":"BTC_USDT","type":"direct","quanto_multiplier":"0.0001"}'
    snapshot = build_contract_snapshot(
        {
            "name": "BTC_USDT",
            "type": "direct",
            "quanto_multiplier": "0.0001",
            "funding_interval": 28800,
            "config_change_time": "1799000000",
        },
        settlement="usdt",
        observed_at=datetime(2026, 12, 24, 8, tzinfo=timezone.utc),
        raw_response=raw,
    )
    first = persist_contract_snapshot_v2(
        migrated_db, snapshot, raw_response=raw
    )
    second = persist_contract_snapshot_v2(
        migrated_db, snapshot, raw_response=raw
    )
    assert first == second
    assert migrated_db.execute(
        "SELECT COUNT(*) FROM funding_contract_snapshots"
    ).fetchone()[0] == 1
    row = migrated_db.execute(
        """SELECT raw_contract_type,normalized_contract_type,effective_from_utc,
                  effective_to_utc,validity_basis,historical_applicability_verified,
                  raw_response,raw_response_sha256,raw_response_byte_length
           FROM funding_contract_snapshots WHERE snapshot_id=?""",
        (first,),
    ).fetchone()
    assert row[:6] == ("direct", "UNKNOWN", None, None, "UNKNOWN", 0)
    assert bytes(row[6]) == raw
    assert row[7] == snapshot["raw_response_sha256"]
    assert row[8] == len(raw)


def test_v2_contract_snapshot_rejects_inferred_history_and_tampered_bytes(migrated_db):
    raw = b'{"name":"BTC_USDT","type":"direct"}'
    snapshot = build_contract_snapshot(
        {"name": "BTC_USDT", "type": "direct"},
        settlement="usdt",
        observed_at=datetime(2026, 12, 24, 9, tzinfo=timezone.utc),
        raw_response=raw,
    )
    invalid_history = dict(snapshot)
    invalid_history["effective_from_utc"] = "2026-01-01T00:00:00+00:00"
    with pytest.raises(ValueError, match="validity"):
        persist_contract_snapshot_v2(
            migrated_db, invalid_history, raw_response=raw
        )
    with pytest.raises(ValueError, match="hash/length mismatch"):
        persist_contract_snapshot_v2(
            migrated_db, snapshot, raw_response=raw + b" "
        )
    assert migrated_db.execute(
        "SELECT COUNT(*) FROM funding_contract_snapshots"
    ).fetchone()[0] == 0


def test_v2_contract_snapshot_can_store_metadata_without_raw_response(migrated_db):
    snapshot = build_contract_snapshot(
        {"name": "ETH_USDT", "type": "inverse"},
        settlement="usdt",
        observed_at=datetime(2026, 12, 24, 10, tzinfo=timezone.utc),
    )
    snapshot_id = persist_contract_snapshot_v2(migrated_db, snapshot)
    row = migrated_db.execute(
        """SELECT raw_response,raw_response_sha256,raw_response_byte_length,
                  normalized_contract_type,validity_basis
           FROM funding_contract_snapshots WHERE snapshot_id=?""",
        (snapshot_id,),
    ).fetchone()
    assert row == (None, None, None, "UNKNOWN", "UNKNOWN")



def test_read_only_provenance_audit_passes_valid_source_chain(migrated_db):
    event, _ = find_manifest_event(migrated_db)
    stamp = event[3] // 1000
    fetched = datetime(2026, 12, 24, 11, tzinfo=timezone.utc)
    batch = make_batch(stamp, float(event[4]), fetched)
    persist_funding_batches_v2(migrated_db, [batch])

    raw_contract = b'{"name":"BTC_USDT","type":"direct"}'
    snapshot = build_contract_snapshot(
        {"name": "BTC_USDT", "type": "direct"},
        settlement="usdt",
        observed_at=fetched,
        raw_response=raw_contract,
    )
    persist_contract_snapshot_v2(
        migrated_db, snapshot, raw_response=raw_contract
    )

    result = audit_funding_provenance_v1(migrated_db)
    assert result["status"] == "PASS"
    assert result["checked_source_batches"] == 1
    assert result["checked_contract_snapshots"] == 1
    assert result["counts"]["funding_row_source_links"] == 1
    assert result["counts"]["funding_manifest_source_links"] == 1
    assert result["violations"] == []
    assert result["read_only"] is True


def test_read_only_provenance_audit_detects_raw_response_tampering(migrated_db):
    event, _ = find_manifest_event(migrated_db)
    stamp = event[3] // 1000
    batch = make_batch(
        stamp, float(event[4]),
        datetime(2026, 12, 24, 12, tzinfo=timezone.utc),
    )
    persist_funding_batches_v2(migrated_db, [batch])
    original = migrated_db.execute(
        "SELECT raw_response FROM funding_source_batches WHERE source_id=?",
        (batch["provenance"]["source_id"],),
    ).fetchone()[0]
    tampered = bytearray(original)
    tampered[0] = tampered[0] ^ 1
    migrated_db.execute(
        """UPDATE funding_source_batches SET raw_response=?
           WHERE source_id=?""",
        (sqlite3.Binary(bytes(tampered)), batch["provenance"]["source_id"]),
    )

    result = audit_funding_provenance_v1(migrated_db)
    assert result["status"] == "FAIL"
    assert any(
        item["kind"] == "raw_sha256_mismatch"
        for item in result["violations"]
    )


def test_read_only_provenance_audit_warns_on_unlinked_source_batch(migrated_db):
    batch = make_batch(
        1_780_000_000, 0.0001,
        datetime(2026, 12, 24, 13, tzinfo=timezone.utc),
    )
    batch["records"] = []
    persist_funding_batches_v2(migrated_db, [batch])
    result = audit_funding_provenance_v1(migrated_db)
    assert result["status"] == "PASS"
    assert any(
        item["kind"] == "source_batch_without_links"
        for item in result["warnings"]
    )



def test_disposable_backup_restore_recovers_corrupted_provenance_chain(migrated_db, tmp_path):
    event, _ = find_manifest_event(migrated_db)
    stamp = event[3] // 1000
    batch = make_batch(
        stamp, float(event[4]),
        datetime(2026, 12, 24, 14, tzinfo=timezone.utc),
    )
    persist_funding_batches_v2(migrated_db, [batch])
    assert audit_funding_provenance_v1(migrated_db)["status"] == "PASS"

    backup = sqlite3.connect(tmp_path / "verified-backup.sqlite")
    migrated_db.backup(backup)
    backup.commit()

    original = migrated_db.execute(
        "SELECT raw_response FROM funding_source_batches WHERE source_id=?",
        (batch["provenance"]["source_id"],),
    ).fetchone()[0]
    tampered = bytearray(original)
    tampered[-1] = tampered[-1] ^ 1
    migrated_db.execute(
        "UPDATE funding_source_batches SET raw_response=? WHERE source_id=?",
        (sqlite3.Binary(bytes(tampered)), batch["provenance"]["source_id"]),
    )
    migrated_db.commit()
    assert audit_funding_provenance_v1(migrated_db)["status"] == "FAIL"

    backup.backup(migrated_db)
    migrated_db.commit()
    assert audit_funding_provenance_v1(migrated_db)["status"] == "PASS"
    backup.close()



def test_mock_collector_to_v2_adapter_end_to_end_without_live_network(migrated_db, monkeypatch):
    import asyncio
    from app.market import funding_history as funding_module

    event, _ = find_manifest_event(migrated_db)
    stamp = event[3] // 1000
    rate = float(event[4])
    raw = json.dumps([{"t": stamp, "r": str(rate)}], separators=(",", ":")).encode()

    class FakeResponse:
        content = raw

        def raise_for_status(self):
            return None

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, path, *, params):
            assert path == "/futures/usdt/funding_rate"
            assert params["contract"] == "BTC_USDT"
            assert params["from"] == stamp
            assert params["to"] == stamp
            return FakeResponse()

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(
        funding_module.httpx, "AsyncClient",
        lambda **kwargs: FakeClient(),
    )
    monkeypatch.setattr(funding_module.asyncio, "sleep", no_sleep)

    payload = asyncio.run(funding_module.collect_funding_history(
        ("BTCUSDT",),
        from_timestamp=stamp,
        to_timestamp=stamp,
        include_provenance=True,
    ))
    assert payload["errors"] == {}
    assert len(payload["source_batches"]) == 1
    batch = payload["source_batches"][0]
    assert batch["raw_response"] == raw
    assert batch["records"] == payload["records"]

    result = persist_funding_batches_v2(migrated_db, payload["source_batches"])
    assert result["source_batches_inserted"] == 1
    assert result["observations_inserted"] == 0
    assert result["source_links_inserted"] == 1
    assert result["manifest_links_inserted"] == 1
    assert audit_funding_provenance_v1(migrated_db)["status"] == "PASS"



def test_v2_adapter_rejects_raw_supported_event_outside_requested_range(migrated_db):
    stamp = 1_780_000_000
    raw = json.dumps([{"t": stamp, "r": "0.0001"}], separators=(",", ":")).encode()
    fetched = datetime(2026, 12, 24, 15, tzinfo=timezone.utc)
    provenance = build_funding_source_provenance(
        symbol="BTCUSDT",
        settlement="usdt",
        endpoint="/futures/usdt/funding_rate",
        requested_from=stamp + 1,
        requested_to=stamp + 60,
        fetched_at=fetched,
        raw_response=raw,
    )
    batch = {
        "provenance": provenance,
        "request_params": {"contract": "BTC_USDT"},
        "raw_response": raw,
        "records": [{
            "symbol": "BTCUSDT",
            "timestamp": stamp,
            "funding_rate": 0.0001,
        }],
    }
    with pytest.raises(ValueError, match="before the requested time range"):
        persist_funding_batches_v2(migrated_db, [batch])
    assert migrated_db.execute(
        "SELECT COUNT(*) FROM funding_source_batches"
    ).fetchone()[0] == 0



def test_v2_adapter_rejects_raw_supported_event_outside_requested_range(migrated_db):
    stamp = 1_780_000_000
    raw = json.dumps([{"t": stamp, "r": "0.0001"}], separators=(",", ":")).encode()
    fetched = datetime(2026, 12, 24, 15, tzinfo=timezone.utc)
    provenance = build_funding_source_provenance(
        symbol="BTCUSDT", settlement="usdt",
        endpoint="/futures/usdt/funding_rate",
        requested_from=stamp + 1, requested_to=stamp + 60,
        fetched_at=fetched, raw_response=raw,
    )
    batch = {
        "provenance": provenance,
        "request_params": {"contract": "BTC_USDT"},
        "raw_response": raw,
        "records": [{"symbol": "BTCUSDT", "timestamp": stamp, "funding_rate": 0.0001}],
    }
    with pytest.raises(ValueError, match="before the requested time range"):
        persist_funding_batches_v2(migrated_db, [batch])
    assert migrated_db.execute(
        "SELECT COUNT(*) FROM funding_source_batches"
    ).fetchone()[0] == 0


def test_mock_collector_discards_partial_source_batches_after_later_window_failure(monkeypatch):
    import asyncio
    from app.market import funding_history as funding_module

    class FakeClient:
        async def __aenter__(self):
            return self
        async def __aexit__(self, exc_type, exc, tb):
            return False

    calls = []
    async def fake_fetch(client, symbol, *, limit=1000, from_timestamp=None, to_timestamp=None):
        calls.append((from_timestamp, to_timestamp))
        if len(calls) == 2:
            raise RuntimeError("simulated second-window failure")
        raw = json.dumps([{"t": from_timestamp, "r": "0.0001"}]).encode()
        fetched = datetime(2026, 12, 24, 16, tzinfo=timezone.utc)
        provenance = build_funding_source_provenance(
            symbol=symbol, settlement="usdt",
            endpoint="/futures/usdt/funding_rate",
            requested_from=from_timestamp, requested_to=to_timestamp,
            fetched_at=fetched, raw_response=raw,
        )
        return {
            "records": [{
                "symbol": symbol, "timestamp": from_timestamp,
                "funding_rate": 0.0001, "fetched_at": fetched.isoformat(),
            }],
            "provenance": provenance,
            "request_params": {"contract": "BTC_USDT", "from": from_timestamp, "to": to_timestamp},
            "raw_response": raw,
        }

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(funding_module.httpx, "AsyncClient", lambda **kwargs: FakeClient())
    monkeypatch.setattr(funding_module, "fetch_symbol_with_provenance", fake_fetch)
    monkeypatch.setattr(funding_module.asyncio, "sleep", no_sleep)

    start = 1_780_000_000
    payload = asyncio.run(funding_module.collect_funding_history(
        ("BTCUSDT",), from_timestamp=start,
        to_timestamp=start + 31 * 86400, include_provenance=True,
    ))
    assert len(calls) == 2
    assert "BTCUSDT" in payload["errors"]
    assert payload["source_batches"] == []
    assert payload["records"] == []
