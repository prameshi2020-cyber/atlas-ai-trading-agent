import json
import sqlite3

import pytest

from app.market.funding_acquisition_checkpoint import (
    create_acquisition_run, initialize_checkpoint_schema, record_completed_leaf,
)
from app.market.funding_acquisition_observability import (
    AcquisitionObservabilityError, build_acquisition_recovery_report,
)

def setup_run(ranges=((100,149),(150,199))):
    conn = sqlite3.connect(":memory:")
    initialize_checkpoint_schema(conn)
    create_acquisition_run(conn, run_id="obs-run", symbol="BTCUSDT",
        requested_from=100, requested_to=199, api_limit=1000,
        created_at_utc="2026-12-24T00:00:00Z", ranges=list(ranges))
    return conn

def add_leaf(conn, start, end, source_id, timestamps, raw=None):
    records = [{"symbol":"BTCUSDT","timestamp":t,"funding_rate":0.001} for t in timestamps]
    raw = raw or json.dumps([{"t":t,"r":"0.001"} for t in timestamps],separators=(",",":")).encode()
    envelope = {"provenance":{"source_id":source_id},
                "request_params":{"from":start,"to":end},
                "records":records,"raw_response":raw}
    record_completed_leaf(conn,run_id="obs-run",range_from=start,range_to=end,
        source_id=source_id,raw_response=raw,record_count=len(records),
        completed_at_utc="2026-12-24T00:01:00Z",batch_envelope=envelope)

def test_report_is_read_only_and_surfaces_pending_recovery():
    conn=setup_run()
    add_leaf(conn,100,149,"source-a",[110])
    before=conn.total_changes
    report=build_acquisition_recovery_report(conn,"obs-run")
    assert conn.total_changes == before
    assert report["read_only"] is True
    assert report["recovery_status"] == "PARTIAL"
    assert report["summary"]["completed_leaves"] == 1
    assert report["summary"]["pending_leaves"] == 1
    assert report["pending_ranges"] == [[150,199]]
    conn.close()

def test_report_detects_unregistered_range_coverage_gap():
    conn=setup_run(ranges=((100,120),(130,199)))
    report=build_acquisition_recovery_report(conn,"obs-run")
    assert report["coverage_gaps"] == [[121,129]]
    assert any(x["kind"]=="unregistered_requested_range" for x in report["warnings"])
    conn.close()

def test_event_gap_analysis_requires_explicit_cadence_and_reports_missing_slots():
    conn=setup_run(ranges=((100,199),))
    add_leaf(conn,100,199,"source-a",[110,140])
    report=build_acquisition_recovery_report(conn,"obs-run",expected_interval_seconds=10)
    assert report["event_gaps"] == [{"from_timestamp":110,"to_timestamp":140,
        "expected_interval_seconds":10,"missing_intervals_lower_bound":2}]
    conn.close()

def test_report_detects_raw_and_envelope_tampering():
    conn=setup_run(ranges=((100,199),))
    add_leaf(conn,100,199,"source-a",[110])
    conn.execute("UPDATE acquisition_leaves SET raw_response=?",(b"tampered",))
    conn.commit()
    report=build_acquisition_recovery_report(conn,"obs-run")
    kinds={x["kind"] for x in report["issues"]}
    assert "raw_response_integrity_failure" in kinds
    assert report["health"] == "FAIL"
    conn.close()

def test_report_detects_source_id_reuse_and_conflicting_reconciliation_marker():
    conn=setup_run(ranges=((100,149),(150,199)))
    add_leaf(conn,100,149,"source-duplicate",[110])
    add_leaf(conn,150,199,"source-duplicate",[160])
    conn.execute("""CREATE TABLE acquisition_reconciliations (
        run_id TEXT, range_from INTEGER, range_to INTEGER, source_id TEXT,
        response_sha256 TEXT, provenance_audit_status TEXT, reconciled_at_utc TEXT,
        PRIMARY KEY(run_id,range_from,range_to))""")
    conn.execute("INSERT INTO acquisition_reconciliations VALUES(?,?,?,?,?,?,?)",
        ("obs-run",100,149,"wrong-source","wrong-hash","PASS","2026-12-24T00:02:00Z"))
    conn.commit()
    report=build_acquisition_recovery_report(conn,"obs-run")
    kinds={x["kind"] for x in report["issues"]}
    assert "duplicate_source_id_within_run" in kinds
    assert "reconciliation_marker_conflict" in kinds
    assert report["health"] == "FAIL"
    conn.close()

def test_report_rejects_missing_run_and_invalid_interval():
    conn=setup_run()
    with pytest.raises(AcquisitionObservabilityError,match="does not exist"):
        build_acquisition_recovery_report(conn,"missing")
    with pytest.raises(ValueError,match="positive integer"):
        build_acquisition_recovery_report(conn,"obs-run",expected_interval_seconds=0)
    conn.close()


def test_report_fails_on_overlapping_checkpoint_ranges():
    conn = setup_run()
    conn.execute(
        "UPDATE acquisition_leaves SET range_from=140 WHERE run_id='obs-run' AND range_from=150"
    )
    conn.commit()
    report = build_acquisition_recovery_report(conn, "obs-run")
    assert any(issue["kind"] == "overlapping_checkpoint_ranges" for issue in report["issues"])
    assert report["health"] == "FAIL"
    conn.close()


def test_report_fails_on_reconciliation_marker_for_pending_leaf():
    conn = setup_run()
    conn.execute("""CREATE TABLE acquisition_reconciliations (
        run_id TEXT, range_from INTEGER, range_to INTEGER, source_id TEXT,
        response_sha256 TEXT, provenance_audit_status TEXT, reconciled_at_utc TEXT,
        PRIMARY KEY(run_id,range_from,range_to))""")
    conn.execute(
        "INSERT INTO acquisition_reconciliations VALUES(?,?,?,?,?,?,?)",
        ("obs-run", 150, 199, "source-pending", "hash", "PASS", "2026-12-24T00:02:00Z"),
    )
    conn.commit()
    report = build_acquisition_recovery_report(conn, "obs-run")
    assert any(issue["kind"] == "reconciliation_marker_without_complete_leaf"
               for issue in report["issues"])
    assert report["health"] == "FAIL"
    conn.close()
