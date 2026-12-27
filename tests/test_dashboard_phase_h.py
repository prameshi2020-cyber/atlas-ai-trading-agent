from datetime import datetime, timedelta, timezone
import json

from app.dashboard_data import read_phase_h_report


def valid_payload(generated_at):
    return {
        "schema_version": 1,
        "report_type": "phase_h_unified_research_intelligence",
        "status": "REVIEW_REQUIRED",
        "advisory_only": True,
        "execution_authority": "none",
        "deployment_ready": False,
        "component_statuses": {"evidence_quality": "READY_FOR_HUMAN_REVIEW"},
        "components": {"evidence_quality": {"status": "READY_FOR_HUMAN_REVIEW", "report": {}}},
        "claim_support_summary": {"claim_count": 1, "status_counts": {"DIRECT_SUPPORT": 1}},
        "warnings": ["fixture warning"],
        "generated_at": generated_at,
    }


def test_missing_phase_h_artifact_is_not_available_and_keeps_safe_defaults(tmp_path):
    result = read_phase_h_report(tmp_path / "missing.json")
    assert result["available"] is False
    assert result["status"] == "NOT_AVAILABLE"
    assert result["deployment_ready"] is False
    assert result["execution_authority"] == "none"


def test_valid_phase_h_artifact_preserves_status_and_adds_freshness(tmp_path):
    path = tmp_path / "phase_h.json"
    payload = valid_payload(datetime.now(timezone.utc).isoformat())
    path.write_text(json.dumps(payload), encoding="utf-8")
    result = read_phase_h_report(path)
    assert result["available"] is True
    assert result["report_status"] == "REVIEW_REQUIRED"
    assert result["freshness_status"] == "HEALTHY"
    assert result["component_statuses"]["evidence_quality"] == "READY_FOR_HUMAN_REVIEW"


def test_stale_phase_h_artifact_is_marked_stale_without_overwriting_report_status(tmp_path):
    path = tmp_path / "phase_h.json"
    old = datetime.now(timezone.utc) - timedelta(days=3)
    path.write_text(json.dumps(valid_payload(old.isoformat())), encoding="utf-8")
    result = read_phase_h_report(path, max_age_seconds=60)
    assert result["report_status"] == "REVIEW_REQUIRED"
    assert result["freshness_status"] == "STALE"
    assert any("older" in warning for warning in result["warnings"])


def test_phase_h_artifact_with_unsafe_boundary_is_rejected(tmp_path):
    path = tmp_path / "phase_h.json"
    payload = valid_payload(datetime.now(timezone.utc).isoformat())
    payload["deployment_ready"] = True
    path.write_text(json.dumps(payload), encoding="utf-8")
    result = read_phase_h_report(path)
    assert result["available"] is False
    assert result["status"] == "INVALID"
