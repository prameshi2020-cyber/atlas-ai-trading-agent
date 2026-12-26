from datetime import date

from app.knowledge.advisor_evaluation import run_advisor_contract_benchmark
from scripts.build_phase_g_health_report import build_phase_g_health_report


def test_advisor_contract_benchmark_passes_all_deterministic_scenarios():
    report = run_advisor_contract_benchmark()
    assert report.passed is True
    assert report.scenario_count == 7
    assert report.passed_scenarios == 7
    assert report.failures == ()
    assert report.to_dict()["live_model_reliability_verified"] is False


def test_phase_g_health_report_aggregates_all_offline_gates():
    report = build_phase_g_health_report(as_of=date(2026, 12, 26))
    assert report["passed"] is True
    assert report["status"] == "PASS"
    assert all(report["gates"].values())
    assert report["registry"]["entry_count"] == 31
    assert report["registry"]["source_count"] == 66
    assert report["source_audit"]["status_counts"]["current"] == 59
    assert report["source_audit"]["status_counts"]["unknown"] == 7
    assert report["claim_support"]["unreviewed_claim_count"] == 0
    assert report["retrieval"]["case_count"] == 47
    assert report["advisor_contract"]["scenario_count"] == 7
    assert report["advisory_only"] is True
    assert report["execution_authority"] == "none"
    assert any("10/31" in warning for warning in report["warnings"])
