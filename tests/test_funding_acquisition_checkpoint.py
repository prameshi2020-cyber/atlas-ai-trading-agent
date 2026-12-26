import hashlib
import sqlite3

import pytest

from app.market.funding_acquisition_checkpoint import (
    AcquisitionCheckpointError,
    create_acquisition_run,
    initialize_checkpoint_schema,
    load_completed_leaves,
    pending_ranges,
    record_completed_leaf,
    refresh_run_status,
)


def make_db(path=":memory:"):
    conn = sqlite3.connect(path)
    initialize_checkpoint_schema(conn)
    return conn


def make_run(conn):
    create_acquisition_run(
        conn,
        run_id="run-btc-001",
        symbol="BTCUSDT",
        requested_from=100,
        requested_to=199,
        api_limit=1000,
        created_at_utc="2026-12-24T20:00:00Z",
        ranges=[(100, 149), (150, 199)],
        boundary_semantics="UNVERIFIED",
    )


def test_checkpoint_resume_loads_completed_leaf_and_only_pending_range(tmp_path):
    path = tmp_path / "acquisition-checkpoint.sqlite"
    conn = make_db(path)
    make_run(conn)
    raw = b'[{"t":110,"r":"0.001"}]'
    digest = record_completed_leaf(
        conn, run_id="run-btc-001", range_from=100, range_to=149,
        source_id="source-110", raw_response=raw, record_count=1,
        completed_at_utc="2026-12-24T20:01:00Z",
    )
    conn.close()

    resumed = sqlite3.connect(path)
    leaves = load_completed_leaves(resumed, "run-btc-001")
    assert len(leaves) == 1
    assert leaves[0]["raw_response"] == raw
    assert leaves[0]["response_sha256"] == digest == hashlib.sha256(raw).hexdigest()
    assert pending_ranges(resumed, "run-btc-001") == [(150, 199)]
    assert refresh_run_status(resumed, "run-btc-001") == "RUNNING"

    second_raw = b'[{"t":160,"r":"0.002"}]'
    record_completed_leaf(
        resumed, run_id="run-btc-001", range_from=150, range_to=199,
        source_id="source-160", raw_response=second_raw, record_count=1,
        completed_at_utc="2026-12-24T20:02:00Z",
    )
    assert pending_ranges(resumed, "run-btc-001") == []
    assert refresh_run_status(resumed, "run-btc-001") == "COMPLETE"
    resumed.close()


def test_checkpoint_is_idempotent_for_exact_completed_leaf_and_rejects_conflict():
    conn = make_db()
    make_run(conn)
    kwargs = dict(
        run_id="run-btc-001", range_from=100, range_to=149,
        source_id="source-110", raw_response=b'{"t":110}',
        record_count=1, completed_at_utc="2026-12-24T20:01:00Z",
    )
    first = record_completed_leaf(conn, **kwargs)
    second = record_completed_leaf(conn, **kwargs)
    assert first == second
    with pytest.raises(AcquisitionCheckpointError, match="conflicts"):
        record_completed_leaf(conn, **{**kwargs, "raw_response": b'{"t":111}'})
    conn.close()


def test_checkpoint_rejects_corrupted_raw_evidence_on_resume():
    conn = make_db()
    make_run(conn)
    raw = b'{"t":110}'
    record_completed_leaf(
        conn, run_id="run-btc-001", range_from=100, range_to=149,
        source_id="source-110", raw_response=raw, record_count=1,
        completed_at_utc="2026-12-24T20:01:00Z",
    )
    conn.execute("PRAGMA ignore_check_constraints=ON")
    conn.execute(
        "UPDATE acquisition_leaves SET raw_response=? WHERE run_id=?",
        (sqlite3.Binary(b'{"t":111}'), "run-btc-001"),
    )
    conn.commit()
    conn.execute("PRAGMA ignore_check_constraints=OFF")
    with pytest.raises(AcquisitionCheckpointError, match="integrity check"):
        load_completed_leaves(conn, "run-btc-001")
    conn.close()


def test_checkpoint_run_creation_rejects_overlapping_or_out_of_scope_ranges():
    conn = make_db()
    with pytest.raises(ValueError, match="overlap"):
        create_acquisition_run(
            conn, run_id="bad-overlap", symbol="BTCUSDT",
            requested_from=100, requested_to=199, api_limit=100,
            created_at_utc="2026-12-24T20:00:00Z",
            ranges=[(100, 160), (160, 199)],
        )
    with pytest.raises(ValueError, match="contained"):
        create_acquisition_run(
            conn, run_id="bad-range", symbol="BTCUSDT",
            requested_from=100, requested_to=199, api_limit=100,
            created_at_utc="2026-12-24T20:00:00Z",
            ranges=[(99, 150)],
        )
    assert conn.execute("SELECT COUNT(*) FROM acquisition_runs").fetchone()[0] == 0
    conn.close()


def test_checkpoint_does_not_mark_run_complete_until_every_leaf_is_durable():
    conn = make_db()
    make_run(conn)
    raw = b'{"t":110}'
    record_completed_leaf(
        conn, run_id="run-btc-001", range_from=100, range_to=149,
        source_id="source-110", raw_response=raw, record_count=1,
        completed_at_utc="2026-12-24T20:01:00Z",
    )
    assert refresh_run_status(conn, "run-btc-001") == "RUNNING"
    assert conn.execute(
        "SELECT status FROM acquisition_runs WHERE run_id='run-btc-001'"
    ).fetchone()[0] == "RUNNING"
    conn.close()


def test_checkpoint_persists_complete_batch_envelope_and_detects_tampering():
    conn = make_db()
    make_run(conn)
    raw = b'[{"t":110,"r":"0.001"}]'
    envelope = {
        "provenance": {"source_id": "source-110", "symbol": "BTCUSDT"},
        "request_params": {"contract": "BTC_USDT", "from": 100, "to": 149},
        "records": [{"symbol": "BTCUSDT", "timestamp": 110, "funding_rate": 0.001}],
        "raw_response": raw,
    }
    record_completed_leaf(
        conn, run_id="run-btc-001", range_from=100, range_to=149,
        source_id="source-110", raw_response=raw, record_count=1,
        completed_at_utc="2026-12-24T20:01:00Z", batch_envelope=envelope,
    )
    leaf = load_completed_leaves(conn, "run-btc-001")[0]
    assert leaf["batch_envelope"] == envelope

    conn.execute(
        "UPDATE acquisition_leaves SET records_json=? WHERE run_id=?",
        ('[{"symbol":"BTCUSDT","timestamp":111,"funding_rate":0.001}]', "run-btc-001"),
    )
    conn.commit()
    with pytest.raises(AcquisitionCheckpointError, match="envelope failed integrity"):
        load_completed_leaves(conn, "run-btc-001")
    conn.close()


def test_checkpoint_envelope_exact_retry_and_conflict():
    conn = make_db()
    make_run(conn)
    raw = b'{"t":110}'
    envelope = {
        "provenance": {"source_id": "source-110"},
        "request_params": {"from": 100, "to": 149},
        "records": [{"timestamp": 110}],
        "raw_response": raw,
    }
    args = dict(
        run_id="run-btc-001", range_from=100, range_to=149,
        source_id="source-110", raw_response=raw, record_count=1,
        completed_at_utc="2026-12-24T20:01:00Z", batch_envelope=envelope,
    )
    record_completed_leaf(conn, **args)
    record_completed_leaf(conn, **args)
    conflict = {**envelope, "request_params": {"from": 101, "to": 149}}
    with pytest.raises(AcquisitionCheckpointError, match="conflicts"):
        record_completed_leaf(conn, **{**args, "batch_envelope": conflict})
    conn.close()


def test_checkpoint_schema_v1_migrates_additively_to_v2():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE acquisition_checkpoint_schema(singleton INTEGER PRIMARY KEY CHECK(singleton=1), schema_version INTEGER NOT NULL)"
    )
    conn.execute("INSERT INTO acquisition_checkpoint_schema VALUES(1,1)")
    conn.execute(
        """CREATE TABLE acquisition_leaves (
            run_id TEXT NOT NULL REFERENCES acquisition_runs(run_id) ON DELETE CASCADE,
            range_from INTEGER NOT NULL, range_to INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('PENDING','COMPLETE')),
            source_id TEXT, raw_response BLOB, response_sha256 TEXT,
            response_byte_length INTEGER, record_count INTEGER, completed_at_utc TEXT,
            PRIMARY KEY(run_id,range_from,range_to), CHECK(range_to >= range_from)
        )"""
    )
    initialize_checkpoint_schema(conn)
    version = conn.execute(
        "SELECT schema_version FROM acquisition_checkpoint_schema WHERE singleton=1"
    ).fetchone()[0]
    columns = {row[1] for row in conn.execute("PRAGMA table_info(acquisition_leaves)")}
    assert version == 2
    assert {"provenance_json", "request_params_json", "records_json", "envelope_sha256"} <= columns
    conn.close()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"requested_from": 100.5},
        {"requested_to": True},
        {"ranges": [(100, 149.9)]},
        {"ranges": [(100, False)]},
    ],
)
def test_checkpoint_run_creation_rejects_non_integer_time_bounds(kwargs):
    conn = make_db()
    args = {
        "run_id": "strict-types",
        "symbol": "BTCUSDT",
        "requested_from": 100,
        "requested_to": 199,
        "api_limit": 100,
        "created_at_utc": "2026-12-24T20:00:00Z",
        "ranges": [(100, 199)],
    }
    args.update(kwargs)
    with pytest.raises(ValueError, match="integer"):
        create_acquisition_run(conn, **args)
    assert conn.execute("SELECT COUNT(*) FROM acquisition_runs").fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize(
    ("range_from", "range_to"),
    [(100.1, 149), (100, True), (150, 149)],
)
def test_checkpoint_leaf_rejects_invalid_range_types_or_order(range_from, range_to):
    conn = make_db()
    make_run(conn)
    with pytest.raises(ValueError):
        record_completed_leaf(
            conn, run_id="run-btc-001", range_from=range_from, range_to=range_to,
            source_id="source-invalid", raw_response=b'{"t":110}',
            record_count=1, completed_at_utc="2026-12-24T20:01:00Z",
        )
    assert conn.execute(
        "SELECT status FROM acquisition_leaves WHERE run_id='run-btc-001' AND range_from=100"
    ).fetchone()[0] == "PENDING"
    conn.close()


def test_checkpoint_run_creation_rejects_duplicate_ranges():
    conn = make_db()
    with pytest.raises(ValueError, match="duplicates"):
        create_acquisition_run(
            conn, run_id="duplicate-ranges", symbol="BTCUSDT",
            requested_from=100, requested_to=199, api_limit=100,
            created_at_utc="2026-12-24T20:00:00Z",
            ranges=[(100, 199), (100, 199)],
        )
    assert conn.execute("SELECT COUNT(*) FROM acquisition_runs").fetchone()[0] == 0
    conn.close()


def test_checkpoint_enforces_per_leaf_and_per_run_raw_byte_budgets(monkeypatch):
    import app.market.funding_acquisition_checkpoint as checkpoint

    monkeypatch.setattr(checkpoint, "MAX_LEAF_RAW_BYTES", 8)
    monkeypatch.setattr(checkpoint, "MAX_RUN_RAW_BYTES", 12)
    conn = make_db()
    make_run(conn)
    with pytest.raises(ValueError, match="leaf limit"):
        record_completed_leaf(
            conn, run_id="run-btc-001", range_from=100, range_to=149,
            source_id="too-large", raw_response=b"123456789",
            record_count=0, completed_at_utc="2026-12-24T20:01:00Z",
        )
    record_completed_leaf(
        conn, run_id="run-btc-001", range_from=100, range_to=149,
        source_id="within-budget", raw_response=b"12345678",
        record_count=0, completed_at_utc="2026-12-24T20:01:00Z",
    )
    with pytest.raises(ValueError, match="run limit"):
        record_completed_leaf(
            conn, run_id="run-btc-001", range_from=150, range_to=199,
            source_id="over-run-budget", raw_response=b"12345",
            record_count=0, completed_at_utc="2026-12-24T20:02:00Z",
        )
    assert conn.execute(
        "SELECT COUNT(*) FROM acquisition_leaves WHERE status='COMPLETE'"
    ).fetchone()[0] == 1
    conn.close()
