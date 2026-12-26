import numpy as np
import pandas as pd

from app.analysis.portfolio_readiness import (
    assess_signal_quality_advisory,
    build_correlation_risk,
    evaluate_portfolio_readiness,
    evaluate_promotion_criteria,
)


def ready_payload():
    return {
        "metrics": {"total_trades": 50, "total_return_pct": 8.0, "max_drawdown_pct": 7.0, "profit_factor": 1.3},
        "walk_forward": {"median_oos_return_pct": 2.0, "positive_return_folds": 2,
                          "folds": [{}, {}, {}]},
        "stress_scenarios": {"double_costs": {"total_return_pct": 1.0}},
        "data_quality": {s: {"data_quality": "GOOD"} for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT")},
        "funding_quality": {"status": "HEALTHY"},
    }


def test_readiness_gate_passes_only_when_all_research_checks_pass():
    result = evaluate_portfolio_readiness(ready_payload())
    assert result["status"] == "READY_FOR_PAPER_REVIEW"
    assert result["passed_checks"] == result["total_checks"]
    assert result["live_trading_authorized"] is False
    assert result["execution_enabled"] is False


def test_readiness_gate_blocks_weak_oos_and_drawdown():
    payload = ready_payload()
    payload["walk_forward"]["positive_return_folds"] = 1
    payload["walk_forward"]["median_oos_return_pct"] = -0.2
    payload["metrics"]["max_drawdown_pct"] = 12.0
    result = evaluate_portfolio_readiness(payload)
    assert result["status"] == "NOT_READY"
    assert "walk_forward_fold_consistency" in result["blocking_reasons"]
    assert "drawdown_within_configured_limit" in result["blocking_reasons"]


def test_readiness_gate_blocks_missing_data_funding_and_small_sample():
    payload = ready_payload()
    payload["funding_quality"]["status"] = "PARTIAL"
    payload["data_quality"]["SOLUSDT"]["data_quality"] = "DEGRADED"
    payload["metrics"]["total_trades"] = 12
    result = evaluate_portfolio_readiness(payload)
    assert result["status"] == "NOT_READY"
    assert not result["checks"]["complete_market_data"]
    assert not result["checks"]["complete_funding_history"]
    assert not result["checks"]["minimum_trade_sample"]


def test_correlation_radar_detects_high_positive_correlation():
    rng = np.random.default_rng(42)
    base = rng.normal(0, 0.01, 100)
    stamps = pd.date_range("2026-01-01", periods=101, freq="h", tz="UTC")
    close_a = 100 * np.cumprod(np.r_[1.0, 1.0 + base])
    close_b = 200 * np.cumprod(np.r_[1.0, 1.0 + base * 0.95 + rng.normal(0, 0.0001, 100)])
    frames = {
        "BTCUSDT": pd.DataFrame({"timestamp": stamps, "close": close_a}),
        "ETHUSDT": pd.DataFrame({"timestamp": stamps, "close": close_b}),
    }
    result = build_correlation_risk(frames, windows=(30, 60))
    assert result["status"] == "HEALTHY"
    assert result["concentration_level"] == "HIGH"
    assert result["highest_absolute_pair"] == "BTCUSDT-ETHUSDT"
    assert result["advisory_only"] is True


def test_correlation_radar_reports_insufficient_history():
    stamps = pd.date_range("2026-01-01", periods=20, freq="h", tz="UTC")
    frames = {s: pd.DataFrame({"timestamp": stamps, "close": np.arange(20) + 100}) for s in ("BTC", "ETH")}
    result = build_correlation_risk(frames)
    assert result["status"] == "INSUFFICIENT_DATA"


def test_signal_quality_advisory_flags_phase_c_failure_modes_and_stays_advisory():
    result = assess_signal_quality_advisory(
        confidence=0.65,
        volatility_regime="HIGH",
        volume_ratio=1.75,
        expected_gross_return_pct=0.11,
        round_trip_cost_pct=0.30,
    )
    assert result["quality_tier"] == "ELEVATED_RISK"
    assert set(result["risk_warning_codes"]) == {
        "HIGH_VOL_WHIPSAW",
        "VOLUME_EXHAUSTION",
        "LOW_CONFIDENCE",
        "COST_HURDLE_GAP",
    }
    assert result["advisory_only"] is True
    assert result["trade_instruction"] is None
    assert result["live_trading_authorized"] is False
    assert result["execution_enabled"] is False

    thin = assess_signal_quality_advisory(volume_ratio=0.50, expected_gross_return_pct=0.50)
    assert thin["quality_tier"] == "CAUTION"
    assert thin["risk_warning_codes"] == ["THIN_VOLUME"]


def test_promotion_criteria_blocks_unvalidated_strategy_and_passes_only_full_evidence():
    blocked = evaluate_promotion_criteria(
        oos_events=824,
        mean_gross_return_pct=0.1168,
        mean_net_return_pct=-0.1830,
        ci95_low_pct=-0.3930,
        holm_p_value=1.0,
        positive_folds=0,
        total_folds=2,
        execution_friction_positive_scenarios=0,
        funding_covers_full_sample=False,
    )
    assert blocked["status"] == "NOT_READY_FOR_PROMOTION"
    assert blocked["live_trading_authorized"] is False
    assert blocked["execution_enabled"] is False
    assert "gross_edge_clears_cost_hurdle" in blocked["blocking_reasons"]
    assert "holm_multiple_testing_significant" in blocked["blocking_reasons"]
    assert "complete_funding_coverage_for_full_sample" in blocked["blocking_reasons"]

    passed = evaluate_promotion_criteria(
        oos_events=250,
        mean_gross_return_pct=0.55,
        mean_net_return_pct=0.25,
        ci95_low_pct=0.05,
        holm_p_value=0.01,
        positive_folds=5,
        total_folds=5,
        execution_friction_positive_scenarios=12,
        funding_covers_full_sample=True,
    )
    assert passed["status"] == "READY_FOR_HUMAN_PAPER_REVIEW"
    assert passed["blocking_reasons"] == []
    assert passed["live_trading_authorized"] is False
    assert passed["execution_enabled"] is False
