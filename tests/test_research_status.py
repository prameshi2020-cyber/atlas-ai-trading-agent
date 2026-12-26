import json
from datetime import datetime, timedelta, timezone

from app.dashboard_data import read_research_status, read_signal_advisory_status


def report_payload(generated_at=None):
    return {
        "advisory_only": True,
        "generated_at": generated_at or datetime.now(timezone.utc).isoformat(),
        "briefing": {
            "portfolio_risk_posture": "NORMAL_MONITORING",
            "news_filtering": {"included_news_count": 3},
            "market_report": {"rows": [
                {"symbol": "BTCUSDT", "quality_passed": True},
                {"symbol": "ETHUSDT", "quality_passed": False},
            ]},
        },
        "tournament": {"summaries": [
            {
                "symbol": "BTCUSDT", "timeframe": "1h",
                "selected_candidate_id": "trend_test",
                "approved_candidate_count": 2, "total_candidates": 6,
                "best_oos_return_pct": 1.25, "best_oos_sharpe": 0.8,
                "best_oos_max_drawdown_pct": 4.2,
                "mc_ruin_probability_pct": 2.0, "rejection_reasons": [],
            },
            {
                "symbol": "ETHUSDT", "timeframe": "1h",
                "selected_candidate_id": None,
                "approved_candidate_count": 0, "total_candidates": 6,
                "best_oos_return_pct": None, "best_oos_sharpe": None,
                "best_oos_max_drawdown_pct": None,
                "mc_ruin_probability_pct": None,
                "rejection_reasons": ["No candidate passed."],
            },
        ]},
    }


def test_research_status_reports_fresh_advisory_summary(tmp_path):
    path = tmp_path / "pipeline_summary.json"
    path.write_text(json.dumps(report_payload()), encoding="utf-8")
    result = read_research_status(path)
    assert result["available"] is True
    assert result["status"] == "HEALTHY"
    assert result["advisory_only"] is True
    assert result["asset_count"] == 2
    assert result["approved_asset_count"] == 1
    assert result["news_items"] == 3
    assert result["assets"][0]["quality_passed"] is True
    assert result["assets"][1]["selected_candidate_id"] == "NONE"
    assert result["assets"][1]["rejection_reasons"] == ["No candidate passed."]


def test_research_status_marks_old_report_stale(tmp_path):
    path = tmp_path / "pipeline_summary.json"
    old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    path.write_text(json.dumps(report_payload(old)), encoding="utf-8")
    result = read_research_status(path)
    assert result["status"] == "STALE"
    assert any("older than 24 hours" in item for item in result["warnings"])


def test_research_status_fails_closed_for_missing_or_invalid_reports(tmp_path):
    missing = read_research_status(tmp_path / "missing.json")
    assert missing["available"] is False
    assert missing["status"] == "NOT_AVAILABLE"
    path = tmp_path / "bad.json"
    path.write_text('{"advisory_only": false}', encoding="utf-8")
    assert read_research_status(path)["status"] == "INVALID"
    path.write_text(json.dumps(report_payload("2026-01-01T00:00:00")), encoding="utf-8")
    assert read_research_status(path)["status"] == "INVALID"


def test_research_status_rejects_invalid_freshness_limit(tmp_path):
    path = tmp_path / "pipeline_summary.json"
    with __import__("pytest").raises(ValueError):
        read_research_status(path, max_age_seconds=0)


def test_signal_advisory_status_reads_phase_c_diagnostics_and_fails_closed(tmp_path):
    missing = read_signal_advisory_status(diagnostics_path=tmp_path / "missing.json", friction_path=tmp_path / "m2.json")
    assert missing["available"] is False
    assert missing["status"] == "NOT_AVAILABLE"
    assert missing["execution_enabled"] is False

    diag_path = tmp_path / "diag.json"
    diag_path.write_text(json.dumps({
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "trading_enabled": False,
        "execution_enabled": False,
        "assumptions": {"approx_round_trip_cost_pct": 0.30, "holdout_folds": [4, 5]},
        "baseline": {
            "holdout_non_overlapping": {"events": 824, "mean_gross_return_pct": 0.1168, "mean_net_return_pct": -0.1830},
            "holdout_bootstrap": {"ci95_low_pct": -0.3930, "ci95_high_pct": 0.0601},
        },
        "locked_hypotheses_holdout": [
            {"id": "H1", "verdict": "REJECTED", "holdout_p_positive_holm": 1.0, "holdout_positive_folds": 0},
        ],
    }), encoding="utf-8")

    result = read_signal_advisory_status(diagnostics_path=diag_path, friction_path=tmp_path / "missing_fric.json")
    assert result["available"] is True
    assert result["status"] == "HEALTHY"
    assert result["advisory_only"] is True
    assert result["live_trading_authorized"] is False
    assert result["execution_enabled"] is False
    assert result["signal_quality"]["quality_tier"] == "ELEVATED_RISK"
    assert "COST_HURDLE_GAP" in result["signal_quality"]["risk_warning_codes"]
    assert result["promotion_readiness"]["status"] == "NOT_READY_FOR_PROMOTION"
    assert result["validated_hypothesis_count"] == 0
    assert result["tested_hypothesis_count"] == 1
