"""Read-only observability and integrity reporting for funding acquisition runs."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from app.market.funding_provenance_audit import audit_funding_provenance_v1


class AcquisitionObservabilityError(RuntimeError):
    """Raised when the checkpoint schema or requested run cannot be inspected."""


def build_acquisition_recovery_report(
    checkpoint_conn: sqlite3.Connection,
    run_id: str,
    *,
    provenance_conn: sqlite3.Connection | None = None,
    expected_interval_seconds: int | None = None,
) -> dict[str, Any]:
    """Build a strictly read-only recovery report from caller-owned connections.

    Event-gap detection is opt-in because funding cadence must come from an
    independently verified contract interval, not an inferred default.
    """
    if not isinstance(checkpoint_conn, sqlite3.Connection):
        raise TypeError("checkpoint_conn must be an existing sqlite3.Connection")
    if provenance_conn is not None and not isinstance(provenance_conn, sqlite3.Connection):
        raise TypeError("provenance_conn must be an existing sqlite3.Connection or None")
    if not run_id:
        raise ValueError("run_id is required")
    if expected_interval_seconds is not None and (
        isinstance(expected_interval_seconds, bool)
        or not isinstance(expected_interval_seconds, int)
        or expected_interval_seconds <= 0
    ):
        raise ValueError("expected_interval_seconds must be a positive integer")

    schema = checkpoint_conn.execute(
        "SELECT schema_version FROM acquisition_checkpoint_schema WHERE singleton=1"
    ).fetchone()
    if schema is None or schema[0] != 2:
        raise AcquisitionObservabilityError("checkpoint schema v2 is required")
    run = checkpoint_conn.execute(
        """SELECT run_id,exchange,symbol,dataset,requested_from,requested_to,
                  api_limit,boundary_semantics,created_at_utc,status
           FROM acquisition_runs WHERE run_id=?""", (run_id,)
    ).fetchone()
    if run is None:
        raise AcquisitionObservabilityError("acquisition run does not exist")
    run_data = dict(zip((
        "run_id","exchange","symbol","dataset","requested_from","requested_to",
        "api_limit","boundary_semantics","created_at_utc","status"
    ), run))

    try:
        leaves = checkpoint_conn.execute(
            """SELECT range_from,range_to,status,source_id,raw_response,
                      response_sha256,response_byte_length,record_count,
                      completed_at_utc,provenance_json,request_params_json,
                      records_json,envelope_sha256
               FROM acquisition_leaves WHERE run_id=? ORDER BY range_from,range_to""",
            (run_id,),
        ).fetchall()
    except sqlite3.Error as exc:
        raise AcquisitionObservabilityError(f"cannot inspect checkpoint leaves: {exc}") from exc
    if not leaves:
        raise AcquisitionObservabilityError("run has no registered checkpoint leaves")

    has_reconciliation_table = checkpoint_conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='acquisition_reconciliations'"
    ).fetchone() is not None
    markers = {}
    if has_reconciliation_table:
        markers = {(r[0],r[1]): r[2:] for r in checkpoint_conn.execute(
            """SELECT range_from,range_to,source_id,response_sha256,
                      provenance_audit_status,reconciled_at_utc
               FROM acquisition_reconciliations WHERE run_id=?""", (run_id,)
        ).fetchall()}

    issues: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    leaf_reports = []
    pending_ranges = []
    complete_ranges = []
    all_events: list[tuple[int,str]] = []
    local_source_ids: dict[str, tuple[int,int,str]] = {}
    source_evidence: dict[str, tuple[str | None,int | None,bytes]] = {}
    leaf_status_by_key = {(r[0], r[1]): r[2] for r in leaves}
    for row in leaves:
        (start,end,status,source_id,raw,stored_hash,stored_length,record_count,
         completed_at,provenance_json,request_json,records_json,envelope_hash) = row
        item = {"range_from":start,"range_to":end,"status":status,
                "source_id":source_id,"record_count":record_count,
                "completed_at_utc":completed_at,"raw_integrity":"NOT_APPLICABLE",
                "envelope_integrity":"NOT_APPLICABLE","reconciliation":"NOT_RECONCILED"}
        if status == "PENDING":
            pending_ranges.append([start,end])
            if any(v is not None for v in (source_id,raw,stored_hash,stored_length,record_count,completed_at)):
                issues.append({"kind":"pending_leaf_contains_partial_evidence","range":[start,end]})
        elif status == "COMPLETE":
            complete_ranges.append([start,end])
            raw_bytes = bytes(raw) if raw is not None else b""
            actual_hash = hashlib.sha256(raw_bytes).hexdigest() if raw_bytes else None
            raw_ok = bool(raw_bytes) and actual_hash == stored_hash and len(raw_bytes) == stored_length
            if source_id:
                source_evidence[source_id] = (stored_hash, stored_length, raw_bytes)
            item["raw_integrity"] = "PASS" if raw_ok else "FAIL"
            if not raw_ok:
                issues.append({"kind":"raw_response_integrity_failure","range":[start,end]})
            if source_id in local_source_ids:
                previous = local_source_ids[source_id]
                issues.append({"kind":"duplicate_source_id_within_run","source_id":source_id,
                               "ranges":[[previous[0],previous[1]],[start,end]],
                               "same_digest":previous[2] == (stored_hash or "")})
            else:
                local_source_ids[source_id] = (start,end,stored_hash or "")
            envelope_present = any(v is not None for v in (provenance_json,request_json,records_json,envelope_hash))
            if envelope_present:
                try:
                    if not all(v is not None for v in (provenance_json,request_json,records_json,envelope_hash)):
                        raise ValueError("incomplete envelope columns")
                    payload = {"provenance":json.loads(provenance_json),
                               "request_params":json.loads(request_json),
                               "records":json.loads(records_json)}
                    canonical = json.dumps(payload,sort_keys=True,separators=(",",":"),
                                            ensure_ascii=False,allow_nan=False).encode("utf-8")
                    envelope_ok = (hashlib.sha256(canonical).hexdigest() == envelope_hash
                                   and isinstance(payload["provenance"],dict)
                                   and isinstance(payload["request_params"],dict)
                                   and isinstance(payload["records"],list)
                                   and len(payload["records"]) == record_count)
                    if not envelope_ok:
                        raise ValueError("envelope digest or shape mismatch")
                    item["envelope_integrity"] = "PASS"
                    for event in payload["records"]:
                        if not isinstance(event,dict) or isinstance(event.get("timestamp"),bool) or not isinstance(event.get("timestamp"),int):
                            issues.append({"kind":"invalid_event_timestamp","range":[start,end]})
                            continue
                        ts = event["timestamp"]
                        if not start <= ts <= end:
                            issues.append({"kind":"event_outside_leaf_range","range":[start,end],"timestamp":ts})
                        all_events.append((ts,source_id))
                except (TypeError,ValueError,json.JSONDecodeError) as exc:
                    item["envelope_integrity"] = "FAIL"
                    issues.append({"kind":"envelope_integrity_failure","range":[start,end],"detail":str(exc)})
            else:
                warnings.append({"kind":"legacy_leaf_without_durable_envelope","range":[start,end]})
            marker = markers.get((start,end))
            if marker is not None:
                marker_source,marker_hash,audit_status,reconciled_at = marker
                if (marker_source,marker_hash,audit_status) != (source_id,stored_hash,"PASS"):
                    item["reconciliation"] = "CONFLICT"
                    issues.append({"kind":"reconciliation_marker_conflict","range":[start,end]})
                else:
                    item["reconciliation"] = "PASS"
                    item["reconciled_at_utc"] = reconciled_at
            if source_id is None or not source_id:
                issues.append({"kind":"complete_leaf_missing_source_id","range":[start,end]})
        else:
            issues.append({"kind":"unknown_leaf_status","range":[start,end],"status":status})
        leaf_reports.append(item)

    # Markers may only attest to complete leaves; reject stale/tampered rows.
    for marker_key in markers:
        if leaf_status_by_key.get(marker_key) != "COMPLETE":
            issues.append({"kind":"reconciliation_marker_without_complete_leaf",
                           "range":[marker_key[0],marker_key[1]]})

    # Check registered range coverage and overlaps against the requested interval.
    cursor = run_data["requested_from"]
    coverage_gaps = []
    for start,end in sorted((r[0],r[1]) for r in leaves):
        if end < start or start < run_data["requested_from"] or end > run_data["requested_to"]:
            issues.append({"kind":"checkpoint_leaf_outside_requested_range",
                           "range":[start,end]})
        clipped_start = max(start, run_data["requested_from"])
        clipped_end = min(end, run_data["requested_to"])
        if clipped_end < clipped_start:
            continue
        if clipped_start < cursor:
            issues.append({"kind":"overlapping_checkpoint_ranges","range":[start,end]})
        elif clipped_start > cursor:
            coverage_gaps.append([cursor,clipped_start-1])
        cursor = max(cursor,clipped_end+1)
    if cursor <= run_data["requested_to"]:
        coverage_gaps.append([cursor,run_data["requested_to"]])
    for gap in coverage_gaps:
        warnings.append({"kind":"unregistered_requested_range","range":gap})

    event_gaps = []
    if expected_interval_seconds is not None:
        ordered = sorted(set(ts for ts,_ in all_events))
        for previous,current in zip(ordered,ordered[1:]):
            missing = (current-previous)//expected_interval_seconds - 1
            if missing > 0:
                event_gaps.append({"from_timestamp":previous,"to_timestamp":current,
                                   "expected_interval_seconds":expected_interval_seconds,
                                   "missing_intervals_lower_bound":missing})
    else:
        warnings.append({"kind":"event_cadence_not_assessed",
                         "note":"Pass a verified expected_interval_seconds to enable event-gap analysis."})

    duplicate_rows = checkpoint_conn.execute(
        """SELECT source_id,COUNT(*),COUNT(DISTINCT response_sha256)
           FROM acquisition_leaves WHERE status='COMPLETE' AND source_id IS NOT NULL
           GROUP BY source_id HAVING COUNT(*)>1 ORDER BY source_id"""
    ).fetchall()
    global_duplicates = []
    for sid,count,digest_count in duplicate_rows:
        if sid in local_source_ids or count > 1:
            global_duplicates.append({"source_id":sid,"leaf_count":count,
                                      "distinct_digest_count":digest_count,
                                      "classification":"CONFLICT" if digest_count > 1 else "REUSED"})
    if global_duplicates:
        warnings.append({"kind":"source_id_reuse_across_checkpoint_leaves","items":global_duplicates})
        for duplicate in global_duplicates:
            if duplicate["classification"] == "CONFLICT":
                issues.append({"kind":"source_id_reused_with_conflicting_digests",
                               "source_id":duplicate["source_id"],
                               "distinct_digest_count":duplicate["distinct_digest_count"]})

    provenance_report = None
    if provenance_conn is not None:
        provenance_report = audit_funding_provenance_v1(provenance_conn)
        for item in leaf_reports:
            if item["status"] != "COMPLETE" or not item["source_id"]:
                continue
            stored = provenance_conn.execute(
                "SELECT response_sha256,response_byte_length,raw_response FROM funding_source_batches WHERE source_id=?",
                (item["source_id"],)
            ).fetchone()
            if stored is None:
                item["provenance_readback"] = "MISSING"
                if item["reconciliation"] == "PASS":
                    issues.append({"kind":"marker_without_provenance_batch","source_id":item["source_id"]})
            else:
                expected_evidence = source_evidence.get(item["source_id"])
                stored_raw = bytes(stored[2])
                item["provenance_readback"] = "PASS" if (
                    expected_evidence is not None
                    and stored[0] == expected_evidence[0]
                    and stored[1] == expected_evidence[1]
                    and stored_raw == expected_evidence[2]
                    and len(stored_raw) == stored[1]
                    and hashlib.sha256(stored_raw).hexdigest() == stored[0]
                ) else "FAIL"
                if item["provenance_readback"] == "FAIL":
                    issues.append({"kind":"provenance_readback_mismatch","source_id":item["source_id"]})
        if provenance_report.get("status") != "PASS":
            issues.append({"kind":"provenance_audit_failed","violations":provenance_report.get("violations",[])})

    reconciliation_pending = sum(1 for x in leaf_reports if x["status"] == "COMPLETE" and x["reconciliation"] != "PASS")
    completed = len(complete_ranges)
    pending = len(pending_ranges)
    health = "FAIL" if issues else ("WARN" if warnings else "OK")
    recovery_status = "RECONCILED" if pending == 0 and reconciliation_pending == 0 and completed == len(leaves) else "PARTIAL"
    return {
        "report_version":1,"read_only":True,"health":health,"recovery_status":recovery_status,
        "run":run_data,
        "summary":{"registered_leaves":len(leaves),"completed_leaves":completed,
                   "pending_leaves":pending,"reconciliation_pending":reconciliation_pending,
                   "coverage_gap_count":len(coverage_gaps),"event_gap_count":len(event_gaps),
                   "issue_count":len(issues),"warning_count":len(warnings)},
        "pending_ranges":pending_ranges,"coverage_gaps":coverage_gaps,
        "event_gaps":event_gaps,"leaves":leaf_reports,
        "source_id_reuse":global_duplicates,"provenance_audit":provenance_report,
        "issues":issues,"warnings":warnings,
    }
