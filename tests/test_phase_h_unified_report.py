from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from app.analysis.phase_h_unified_report import build_phase_h_unified_report


def fixture_reports():
    return {
        "evidence_quality": {"status": "PASS", "passed": True, "advisory_only": True, "execution_authority": "none"},
        "comparability": {"status": "REVIEW_REQUIRED", "return_comparison_ready": True, "advisory_only": True, "execution_authority": "none"},
        "event_alignment": {"status": "PASS", "advisory_only": True, "execution_authority": "none"},
        "uncertainty": {"bootstrap": {"lower": -0.01, "upper": 0.02}, "ess": 31, "advisory_only": True, "execution_authority": "none"},
        "advisor_bridge": {
            "overall_evidence_status": "REVIEW_REQUIRED",
            "claim_assessments": [
                {"claim_id": "c1", "status": "DIRECT_SUPPORT"},
                {"claim_id": "c2", "status": "PARTIAL_SUPPORT"},
                {"claim_id": "c3", "status": "UNREVIEWED"},
            ],
            "advisory_only": True,
            "execution_authority": "none",
        },
    }


def test_unified_report_preserves_separate_components_without_composite_score():
    result = build_phase_h_unified_report(fixture_reports())
    assert result["status"] == "REVIEW_REQUIRED"
    assert result["deployment_ready"] is False
    assert result["composite_score"] is None
    assert result["component_statuses"]["uncertainty"] == "DIAGNOSTICS_PRESENT_NOT_A_GATE"
    assert result["claim_support_summary"]["status_counts"] == {
        "DIRECT_SUPPORT": 1, "PARTIAL_SUPPORT": 1, "UNREVIEWED": 1,
    }
    json.dumps(result, allow_nan=False)


def test_blocked_component_blocks_unified_report_without_erasing_other_sections():
    reports = fixture_reports()
    reports["event_alignment"]["status"] = "BLOCKED"
    result = build_phase_h_unified_report(reports)
    assert result["status"] == "BLOCKED"
    assert result["components"]["evidence_quality"]["status"] == "PASS"
    assert result["components"]["event_alignment"]["status"] == "BLOCKED"


def test_h5_direct_support_does_not_upgrade_phase_h_to_deployment_ready():
    reports = fixture_reports()
    reports["advisor_bridge"]["overall_evidence_status"] = "DIRECT_SUPPORT_REVIEWED"
    result = build_phase_h_unified_report(reports)
    assert result["component_statuses"]["advisor_bridge"] == "DIRECT_SUPPORT_REVIEWED"
    assert result["status"] == "REVIEW_REQUIRED"
    assert result["deployment_ready"] is False


def test_all_component_reports_are_required_and_extra_names_rejected():
    reports = fixture_reports()
    del reports["event_alignment"]
    with pytest.raises(ValueError, match="missing Phase H"):
        build_phase_h_unified_report(reports)
    reports = fixture_reports()
    reports["unexpected"] = {}
    with pytest.raises(ValueError, match="unknown Phase H"):
        build_phase_h_unified_report(reports)


@pytest.mark.parametrize("bad", [None, [], "bad"])
def test_component_report_must_be_mapping(bad):
    reports = fixture_reports()
    reports["event_alignment"] = bad
    with pytest.raises(TypeError):
        build_phase_h_unified_report(reports)


def test_non_finite_and_non_json_values_are_rejected():
    reports = fixture_reports()
    reports["uncertainty"]["bad"] = float("nan")
    with pytest.raises(ValueError, match="non-finite"):
        build_phase_h_unified_report(reports)
    reports = fixture_reports()
    reports["uncertainty"]["bad"] = object()
    with pytest.raises(TypeError, match="non-JSON"):
        build_phase_h_unified_report(reports)


def test_authority_boundary_is_enforced_and_missing_markers_fail_closed():
    reports = fixture_reports()
    reports["advisor_bridge"]["execution_authority"] = "orders"
    with pytest.raises(ValueError, match="execution_authority='none'"):
        build_phase_h_unified_report(reports)
    reports = fixture_reports()
    del reports["comparability"]["advisory_only"]
    with pytest.raises(ValueError, match="advisory_only=True"):
        build_phase_h_unified_report(reports)
    reports = fixture_reports()
    del reports["comparability"]["execution_authority"]
    with pytest.raises(ValueError, match="execution_authority='none'"):
        build_phase_h_unified_report(reports)


def test_claim_rows_require_explicit_status():
    reports = fixture_reports()
    reports["advisor_bridge"]["claim_assessments"] = [{"claim_id": "bad"}]
    with pytest.raises(ValueError, match="requires a status"):
        build_phase_h_unified_report(reports)


def test_report_module_has_no_network_or_execution_imports():
    path = Path(__file__).resolve().parents[1] / "app" / "analysis" / "phase_h_unified_report.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    forbidden = ("app.trading", "app.risk", "app.strategy", "requests", "httpx", "aiohttp", "ccxt", "socket", "urllib.request")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [item.name for item in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module]
        else:
            continue
        assert not any(name == prefix or name.startswith(prefix + ".") for name in names for prefix in forbidden)
