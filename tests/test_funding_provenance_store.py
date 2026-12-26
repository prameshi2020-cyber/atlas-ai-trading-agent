from datetime import datetime, timezone
import json
import sqlite3

import pytest

from app.market.funding_provenance import (
    build_contract_snapshot,
    build_funding_source_provenance,
)
from app.market.funding_provenance_store import (
    initialize_provenance_store,
    persist_contract_snapshot,
    persist_funding_batch,
)


def make_batch(raw=None, *, stamp=1_780_000_000, rate=0.0001):
    raw = raw or json.dumps([{"t": stamp, "r": str(rate)}], separators=(",", ":")).encode()
    fetched = datetime(2026, 12, 24, tzinfo=timezone.utc)
    provenance = build_funding_source_provenance(
        symbol="BTCUSDT", settlement="usdt",
        endpoint="/futures/usdt/funding_rate",
        requested_from=stamp, requested_to=stamp,
        fetched_at=fetched, raw_response=raw,
    )
    return {
        "provenance": provenance,
        "request_params": {"contract": "BTC_USDT"},
        "raw_response": raw,
        "records": [{
            "symbol": "BTCUSDT", "timestamp": stamp,
            "funding_rate": rate, "fetched_at": fetched.isoformat(),
        }],
    }


@pytest.fixture
def store(tmp_path):
    conn = sqlite3.connect(tmp_path / "provenance-test.sqlite")
    initialize_provenance_store(conn)
    yield conn
    conn.close()


def test_schema_is_additive_and_foreign_keys_are_enabled(store):
    tables = {r[0] for r in store.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}
    assert {
        "funding_source_batches", "funding_observations",
        "funding_row_source_links", "funding_contract_snapshots",
    } <= tables
    assert store.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert store.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_batch_persistence_is_idempotent_and_retains_exact_bytes(store):
    batch = make_batch()
    first = persist_funding_batch(store, batch)
    second = persist_funding_batch(store, batch)
    assert first == {
        "source_batches_inserted": 1,
        "observations_inserted": 1,
        "source_links_inserted": 1,
    }
    assert second == {
        "source_batches_inserted": 0,
        "observations_inserted": 0,
        "source_links_inserted": 0,
    }
    saved = store.execute(
        "SELECT raw_response,response_sha256,response_byte_length,data_authenticity_verified "
        "FROM funding_source_batches"
    ).fetchone()
    assert bytes(saved[0]) == batch["raw_response"]
    assert saved[1] == batch["provenance"]["response_sha256"]
    assert saved[2] == len(batch["raw_response"])
    assert saved[3] == 0


def test_same_event_observed_in_two_batches_keeps_both_source_links(store):
    first = make_batch()
    persist_funding_batch(store, first)
    later_raw = b'[ { "t": 1780000000, "r": "0.0001" } ]'
    second = make_batch(later_raw)
    second["provenance"] = build_funding_source_provenance(
        symbol="BTCUSDT", settlement="usdt",
        endpoint="/futures/usdt/funding_rate",
        requested_from=1780000000, requested_to=1780000000,
        fetched_at=datetime(2026, 12, 25, tzinfo=timezone.utc),
        raw_response=later_raw,
    )
    second["records"][0]["timestamp"] = 1780000000
    persist_funding_batch(store, second)
    assert store.execute("SELECT COUNT(*) FROM funding_observations").fetchone()[0] == 1
    assert store.execute("SELECT COUNT(*) FROM funding_source_batches").fetchone()[0] == 2
    assert store.execute("SELECT COUNT(*) FROM funding_row_source_links").fetchone()[0] == 2


def test_batch_rejects_tampered_raw_bytes_before_writing(store):
    batch = make_batch()
    batch["raw_response"] = b'[{"t":1780000000,"r":"0.0002"}]'
    with pytest.raises(ValueError, match="does not match"):
        persist_funding_batch(store, batch)
    assert store.execute("SELECT COUNT(*) FROM funding_source_batches").fetchone()[0] == 0
    assert store.execute("SELECT COUNT(*) FROM funding_observations").fetchone()[0] == 0


def test_conflicting_rate_rolls_back_new_batch_and_link(store):
    original = make_batch()
    persist_funding_batch(store, original)
    conflicting = make_batch(
        raw=b'[{"t":1780000000,"r":"0.0002"}]', rate=0.0002
    )
    conflicting["provenance"] = build_funding_source_provenance(
        symbol="BTCUSDT", settlement="usdt",
        endpoint="/futures/usdt/funding_rate",
        requested_from=1780000000, requested_to=1780000000,
        fetched_at=datetime(2026, 12, 25, tzinfo=timezone.utc),
        raw_response=conflicting["raw_response"],
    )
    with pytest.raises(ValueError, match="conflicting"):
        persist_funding_batch(store, conflicting)
    assert store.execute("SELECT COUNT(*) FROM funding_source_batches").fetchone()[0] == 1
    assert store.execute("SELECT COUNT(*) FROM funding_row_source_links").fetchone()[0] == 1


def test_contract_snapshot_stays_unmapped_and_idempotent(store):
    snapshot = build_contract_snapshot(
        {"name": "BTC_USDT", "type": "direct", "quanto_multiplier": "0.0001",
         "funding_interval": 28800, "config_change_time": "1799000000"},
        settlement="usdt", observed_at=datetime(2026, 12, 24, tzinfo=timezone.utc),
    )
    first = persist_contract_snapshot(store, snapshot)
    second = persist_contract_snapshot(store, snapshot)
    assert first == second
    row = store.execute(
        "SELECT normalized_contract_type,effective_from_utc,validity_basis,"
        "historical_applicability_verified FROM funding_contract_snapshots"
    ).fetchone()
    assert row == ("UNKNOWN", None, "UNKNOWN", 0)


def test_contract_snapshot_rejects_inferred_historical_validity(store):
    snapshot = build_contract_snapshot(
        {"name": "BTC_USDT", "type": "direct"},
        settlement="usdt", observed_at=datetime(2026, 12, 24, tzinfo=timezone.utc),
    )
    snapshot["effective_from_utc"] = "2026-01-01T00:00:00+00:00"
    with pytest.raises(ValueError, match="validity"):
        persist_contract_snapshot(store, snapshot)
