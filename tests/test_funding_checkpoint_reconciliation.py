from datetime import datetime, timezone
import json
import sqlite3

import pytest

from app.market.funding_acquisition_checkpoint import (
    create_acquisition_run, initialize_checkpoint_schema, record_completed_leaf,
)
from app.market.funding_checkpoint_reconciliation import (
    AcquisitionReconciliationError, reconcile_checkpoint_leaf,
    reconcile_checkpoint_run,
)
from app.market.funding_provenance import build_funding_source_provenance
from app.market.funding_provenance_migration import apply_funding_provenance_migration


SOURCE = r"E:\ATLAS\data\derivatives\funding_history_v2.sqlite"


def make_provenance_db(tmp_path):
    source = sqlite3.connect(f"file:{SOURCE.replace(chr(92), '/')}?mode=ro", uri=True)
    conn = sqlite3.connect(tmp_path / "provenance.sqlite")
    source.backup(conn)
    source.close()
    apply_funding_provenance_migration(conn, applied_at_utc="2026-12-24T00:00:00+00:00")
    return conn


def make_pair(tmp_path):
    checkpoint = sqlite3.connect(tmp_path / "checkpoint.sqlite")
    initialize_checkpoint_schema(checkpoint)
    provenance_db = make_provenance_db(tmp_path)
    event = provenance_db.execute(
        """SELECT exchange,symbol,funding_time_utc_ms,funding_rate
           FROM funding_rates_v2 WHERE symbol='BTCUSDT'
           ORDER BY funding_time_utc_ms LIMIT 1"""
    ).fetchone()
    stamp, rate = event[2] // 1000, float(event[3])
    raw = json.dumps([{"t": stamp, "r": str(rate)}], separators=(",", ":")).encode()
    fetched = datetime(2026, 12, 24, 21, tzinfo=timezone.utc)
    provenance = build_funding_source_provenance(
        symbol="BTCUSDT", settlement="usdt",
        endpoint="/futures/usdt/funding_rate",
        requested_from=stamp, requested_to=stamp,
        fetched_at=fetched, raw_response=raw,
    )
    batch = {
        "provenance": provenance,
        "request_params": {"contract": "BTC_USDT", "from": stamp, "to": stamp},
        "raw_response": raw,
        "records": [{"symbol": "BTCUSDT", "timestamp": stamp,
                     "funding_rate": rate, "fetched_at": fetched.isoformat()}],
    }
    create_acquisition_run(
        checkpoint, run_id="reconcile-run", symbol="BTCUSDT",
        requested_from=stamp, requested_to=stamp, api_limit=1000,
        created_at_utc="2026-12-24T21:00:00Z", ranges=[(stamp, stamp)],
    )
    record_completed_leaf(
        checkpoint, run_id="reconcile-run", range_from=stamp, range_to=stamp,
        source_id=provenance["source_id"], raw_response=raw, record_count=1,
        completed_at_utc=fetched.isoformat(), batch_envelope=batch,
    )
    return checkpoint, provenance_db, stamp, batch


def test_reconcile_checkpoint_leaf_and_repeat_is_idempotent(tmp_path):
    checkpoint, provenance, stamp, batch = make_pair(tmp_path)
    first = reconcile_checkpoint_leaf(
        checkpoint, provenance, run_id="reconcile-run",
        range_from=stamp, range_to=stamp,
        reconciled_at_utc="2026-12-24T21:01:00Z",
    )
    second = reconcile_checkpoint_leaf(
        checkpoint, provenance, run_id="reconcile-run",
        range_from=stamp, range_to=stamp, batch=batch,
        reconciled_at_utc="2026-12-24T21:02:00Z",
    )
    assert first["status"] == second["status"] == "RECONCILED"
    assert provenance.execute("SELECT COUNT(*) FROM funding_source_batches").fetchone()[0] == 1
    assert checkpoint.execute("SELECT COUNT(*) FROM acquisition_reconciliations").fetchone()[0] == 1
    assert provenance.execute("PRAGMA foreign_key_check").fetchall() == []
    checkpoint.close()
    provenance.close()


def test_reconcile_recovers_crash_after_provenance_commit_before_marker(tmp_path):
    from app.market.funding_provenance_v2_store import persist_funding_batches_v2
    checkpoint, provenance, stamp, batch = make_pair(tmp_path)
    persist_funding_batches_v2(provenance, [batch])
    provenance.commit()  # Simulated crash boundary: provenance durable, marker absent.
    assert checkpoint.execute("SELECT name FROM sqlite_master WHERE name='acquisition_reconciliations'").fetchone() is None

    result = reconcile_checkpoint_leaf(
        checkpoint, provenance, run_id="reconcile-run",
        range_from=stamp, range_to=stamp, batch=batch,
        reconciled_at_utc="2026-12-24T21:03:00Z",
    )
    assert result["status"] == "RECONCILED"
    assert provenance.execute("SELECT COUNT(*) FROM funding_source_batches").fetchone()[0] == 1
    assert checkpoint.execute("SELECT COUNT(*) FROM acquisition_reconciliations").fetchone()[0] == 1
    checkpoint.close()
    provenance.close()


def test_reconcile_rejects_mismatched_checkpoint_raw_before_any_write(tmp_path):
    checkpoint, provenance, stamp, batch = make_pair(tmp_path)
    bad = dict(batch)
    bad["raw_response"] = batch["raw_response"] + b" "
    with pytest.raises(AcquisitionReconciliationError, match="differs"):
        reconcile_checkpoint_leaf(
            checkpoint, provenance, run_id="reconcile-run",
            range_from=stamp, range_to=stamp, batch=bad,
            reconciled_at_utc="2026-12-24T21:04:00Z",
        )
    assert provenance.execute("SELECT COUNT(*) FROM funding_source_batches").fetchone()[0] == 0
    assert checkpoint.execute("SELECT name FROM sqlite_master WHERE name='acquisition_reconciliations'").fetchone() is not None
    assert checkpoint.execute("SELECT COUNT(*) FROM acquisition_reconciliations").fetchone()[0] == 0
    checkpoint.close()
    provenance.close()


def test_reconcile_does_not_mark_checkpoint_when_audit_fails(tmp_path, monkeypatch):
    import app.market.funding_checkpoint_reconciliation as module
    checkpoint, provenance, stamp, batch = make_pair(tmp_path)
    monkeypatch.setattr(module, "audit_funding_provenance_v1",
                        lambda _conn: {"status": "FAIL", "violations": [{"kind": "test"}]})
    with pytest.raises(AcquisitionReconciliationError, match="audit did not PASS"):
        reconcile_checkpoint_leaf(
            checkpoint, provenance, run_id="reconcile-run",
            range_from=stamp, range_to=stamp, batch=batch,
            reconciled_at_utc="2026-12-24T21:05:00Z",
        )
    assert provenance.execute("SELECT COUNT(*) FROM funding_source_batches").fetchone()[0] == 1
    assert checkpoint.execute("SELECT COUNT(*) FROM acquisition_reconciliations").fetchone()[0] == 0
    checkpoint.close()
    provenance.close()


def test_reconcile_checkpoint_run_replays_all_durable_envelopes(tmp_path):
    checkpoint, provenance, stamp, _batch = make_pair(tmp_path)
    result = reconcile_checkpoint_run(
        checkpoint, provenance, run_id="reconcile-run",
        reconciled_at_utc="2026-12-24T21:06:00Z",
    )
    assert result["status"] == "RECONCILED"
    assert result["reconciled_count"] == 1
    assert result["already_reconciled_count"] == 0
    assert result["remaining_count"] == 0
    assert provenance.execute("SELECT COUNT(*) FROM funding_source_batches").fetchone()[0] == 1
    checkpoint.close()
    provenance.close()


def test_reconcile_checkpoint_run_skips_already_verified_leaf_on_resume(tmp_path):
    checkpoint, provenance, stamp, _batch = make_pair(tmp_path)
    reconcile_checkpoint_leaf(
        checkpoint, provenance, run_id="reconcile-run",
        range_from=stamp, range_to=stamp,
        reconciled_at_utc="2026-12-24T21:07:00Z",
    )
    result = reconcile_checkpoint_run(
        checkpoint, provenance, run_id="reconcile-run",
        reconciled_at_utc="2026-12-24T21:08:00Z",
    )
    assert result["status"] == "RECONCILED"
    assert result["reconciled_count"] == 0
    assert result["already_reconciled_count"] == 1
    assert result["remaining_count"] == 0
    assert provenance.execute("SELECT COUNT(*) FROM funding_source_batches").fetchone()[0] == 1
    checkpoint.close()
    provenance.close()


def test_reconcile_checkpoint_run_does_not_claim_complete_with_pending_acquisition(tmp_path):
    checkpoint = sqlite3.connect(tmp_path / "pending-checkpoint.sqlite")
    initialize_checkpoint_schema(checkpoint)
    create_acquisition_run(
        checkpoint, run_id="pending-run", symbol="BTCUSDT",
        requested_from=100, requested_to=199, api_limit=1000,
        created_at_utc="2026-12-24T21:00:00Z",
        ranges=[(100, 149), (150, 199)],
    )
    provenance = sqlite3.connect(":memory:")
    result = reconcile_checkpoint_run(
        checkpoint, provenance, run_id="pending-run",
        reconciled_at_utc="2026-12-24T21:09:00Z",
    )
    assert result["status"] == "PARTIAL"
    assert result["pending_acquisition_count"] == 2
    assert result["remaining_count"] == 0
    checkpoint.close()
    provenance.close()


def test_reconcile_rolls_back_partial_provenance_write_on_injected_failure(tmp_path, monkeypatch):
    import app.market.funding_checkpoint_reconciliation as module
    from app.market.funding_provenance_v2_store import persist_funding_batches_v2 as real_persist

    checkpoint, provenance, stamp, batch = make_pair(tmp_path)

    def write_then_fail(conn, batches):
        real_persist(conn, batches)
        raise RuntimeError("injected crash before provenance commit")

    monkeypatch.setattr(module, "persist_funding_batches_v2", write_then_fail)
    with pytest.raises(RuntimeError, match="injected crash"):
        reconcile_checkpoint_leaf(
            checkpoint, provenance, run_id="reconcile-run",
            range_from=stamp, range_to=stamp,
            reconciled_at_utc="2026-12-24T21:10:00Z",
        )
    assert provenance.execute("SELECT COUNT(*) FROM funding_source_batches").fetchone()[0] == 0
    assert checkpoint.execute("SELECT COUNT(*) FROM acquisition_reconciliations").fetchone()[0] == 0
    checkpoint.close()
    provenance.close()


def test_two_recovery_workers_converge_without_duplicate_provenance(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app.market.funding_checkpoint_reconciliation import initialize_reconciliation_schema

    checkpoint, provenance, stamp, _batch = make_pair(tmp_path)
    initialize_reconciliation_schema(checkpoint)
    checkpoint.close()
    provenance.close()
    barrier = Barrier(2)

    def worker():
        cp = sqlite3.connect(tmp_path / "checkpoint.sqlite", timeout=15)
        pv = sqlite3.connect(tmp_path / "provenance.sqlite", timeout=15)
        pv.execute("PRAGMA foreign_keys=ON")
        try:
            barrier.wait(timeout=10)
            return reconcile_checkpoint_leaf(
                cp, pv, run_id="reconcile-run",
                range_from=stamp, range_to=stamp,
                reconciled_at_utc="2026-12-24T21:11:00Z",
            )
        finally:
            cp.close()
            pv.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _i: worker(), range(2)))
    assert all(item["status"] == "RECONCILED" for item in results)
    verify = sqlite3.connect(tmp_path / "provenance.sqlite")
    check = sqlite3.connect(tmp_path / "checkpoint.sqlite")
    assert verify.execute("SELECT COUNT(*) FROM funding_source_batches").fetchone()[0] == 1
    assert check.execute("SELECT COUNT(*) FROM acquisition_reconciliations").fetchone()[0] == 1
    assert verify.execute("PRAGMA foreign_key_check").fetchall() == []
    verify.close()
    check.close()


def test_reconcile_refuses_connection_with_preexisting_transaction(tmp_path):
    checkpoint, provenance, stamp, _batch = make_pair(tmp_path)
    provenance.execute("BEGIN")
    with pytest.raises(AcquisitionReconciliationError, match="active transaction"):
        reconcile_checkpoint_leaf(
            checkpoint, provenance, run_id="reconcile-run",
            range_from=stamp, range_to=stamp,
            reconciled_at_utc="2026-12-24T21:12:00Z",
        )
    provenance.rollback()
    assert provenance.execute("SELECT COUNT(*) FROM funding_source_batches").fetchone()[0] == 0
    assert checkpoint.execute("SELECT COUNT(*) FROM acquisition_reconciliations").fetchone()[0] == 0
    checkpoint.close()
    provenance.close()
