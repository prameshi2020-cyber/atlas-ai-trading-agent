from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from app.analysis.phase_h_integration import (
    build_phase_h_components, build_phase_h_integration_report,
    run_phase_h_integration,
)

UTC = timezone.utc
BASE = datetime(2026, 1, 1, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[1]


def manifest():
    return {
        "schema_version": 1,
        "evidence": {
            "dataset": {
                "symbol": "BTCUSDT", "asset_class": "CRYPTO", "timeframe": "1h",
                "source": "fixture-only", "dataset_sha256": "a" * 64, "row_count": 500,
                "start_at": BASE.isoformat(), "end_at": (BASE + timedelta(days=180)).isoformat(),
                "retrieved_at": (BASE + timedelta(days=181)).isoformat(),
                "point_in_time_verified": True, "point_in_time_method": "immutable fixture snapshot",
                "revision_policy": "original vintages retained", "source_verification": "verified",
                "duplicate_timestamps": 0, "out_of_order_transitions": 0,
                "missing_ratio": 0.0, "gap_count": 0,
            },
            "design": {
                "hypothesis_id": "fixture_hypothesis", "hypothesis": "A testable fixture hypothesis.",
                "benchmark": "fixture benchmark", "train_start": (BASE + timedelta(days=1)).isoformat(),
                "train_end": (BASE + timedelta(days=90)).isoformat(),
                "test_start": (BASE + timedelta(days=90)).isoformat(),
                "test_end": (BASE + timedelta(days=180)).isoformat(),
                "walk_forward_windows": 3, "holdout_untouched": True,
                "costs_included": True, "cost_model": "fixture costs",
                "candidates_tested": 1, "multiple_testing_method": "",
                "preregistered": True, "falsification_controls": ["negative_control", "benchmark"],
            },
            "outcome": {
                "sample_size": 80, "sample_unit": "trades",
                "out_of_sample_net_return_pct": 2.0, "benchmark_net_return_pct": 1.0,
                "max_drawdown_pct": 5.0, "sharpe_ratio": 0.7,
                "confidence_interval_95": [-0.5, 2.5], "p_value": 0.2,
                "adjusted_p_value": None,
            },
        },
        "comparability": {
            "target_currency": "USD",
            "conventions": [
                {"symbol": "BTCUSDT", "asset_class": "CRYPTO", "quote_currency": "USD", "canonical_unit": "BTC", "timeframe": "1h"},
                {"symbol": "ETHUSDT", "asset_class": "CRYPTO", "quote_currency": "USD", "canonical_unit": "ETH", "timeframe": "1h"},
            ],
        },
        "event_alignment": {"events": [], "cutoffs": []},
        "uncertainty": {
            "returns": [((i % 7) - 3) / 1000 for i in range(60)],
            "bootstrap": {"n_resamples": 200, "seed": 11},
            "trials": 3, "sample_unit": "observations",
            "p_values": [0.03, 0.12, 0.2], "p_value_method": "holm",
            "returns_by_period": [[(i - j) / 1000 for j in range(3)] for i in range(12)],
        },
        "advisor_bridge": {"claims": [], "uncertainty": {"fixture_metadata": "preserved"}},
    }


def test_full_h1_to_h6_orchestration_is_advisory_and_preserves_independent_statuses():
    result = build_phase_h_integration_report(manifest(), knowledge_dir=ROOT / "knowledge")
    assert result["status"] == "REVIEW_REQUIRED"
    assert result["deployment_ready"] is False
    assert result["execution_authority"] == "none"
    assert result["composite_score"] is None
    assert result["component_statuses"]["evidence_quality"] == "READY_FOR_HUMAN_REVIEW"
    assert result["component_statuses"]["comparability"] == "REVIEW_REQUIRED"
    assert result["component_statuses"]["event_alignment"] == "NOT_RUN"
    assert result["component_statuses"]["uncertainty"] == "DIAGNOSTICS_PRESENT_NOT_A_GATE"
    assert result["components"]["uncertainty"]["report"]["diagnostics"]["bootstrap"]["seed"] == 11
    assert result["components"]["advisor_bridge"]["report"]["uncertainty"] == {"fixture_metadata": "preserved"}
    json.dumps(result, allow_nan=False)


def test_blocked_evidence_gate_blocks_unified_report_and_bridge():
    data = manifest()
    data["evidence"]["dataset"]["point_in_time_verified"] = False
    result = build_phase_h_integration_report(data, knowledge_dir=ROOT / "knowledge")
    assert result["status"] == "BLOCKED"
    assert result["component_statuses"]["evidence_quality"] == "BLOCKED"
    assert result["components"]["advisor_bridge"]["report"]["overall_evidence_status"] == "BLOCKED_BY_RESEARCH_QUALITY_GATE"
    assert result["deployment_ready"] is False


def test_nonready_evidence_statuses_never_upgrade_to_pass_in_advisor_bridge():
    insufficient = manifest()
    insufficient["evidence"]["outcome"]["sample_size"] = 10
    result = build_phase_h_integration_report(insufficient, knowledge_dir=ROOT / "knowledge")
    bridge = result["components"]["advisor_bridge"]["report"]
    assert result["component_statuses"]["evidence_quality"] == "INSUFFICIENT_EVIDENCE"
    assert bridge["research_gate_status"] == "REVIEW_REQUIRED"
    assert bridge["overall_evidence_status"] != "DIRECT_SUPPORT_REVIEWED"

    review_required = manifest()
    review_required["evidence"]["design"]["preregistered"] = False
    result = build_phase_h_integration_report(review_required, knowledge_dir=ROOT / "knowledge")
    bridge = result["components"]["advisor_bridge"]["report"]
    assert result["component_statuses"]["evidence_quality"] == "REVIEW_REQUIRED"
    assert bridge["research_gate_status"] == "REVIEW_REQUIRED"


def test_point_in_time_alignment_and_cross_asset_price_alignment_are_built_from_supplied_rows():
    data = manifest()
    symbols = ["BTCUSDT", "ETHUSDT"]
    timestamps = [(BASE + timedelta(hours=i)).isoformat() for i in range(40)]
    data["comparability"]["price_history"] = {
        symbol.lower(): {"timestamps": timestamps, "closes": [100 + i * (1 if symbol == symbols[0] else 2) for i in range(40)]}
        for symbol in symbols
    }
    data["comparability"]["minimum_aligned_returns"] = 30
    data["event_alignment"] = {
        "events": [{
            "event_id": "E1", "source_id": "S1", "event_type": "RATE",
            "event_time": BASE.isoformat(), "published_at": (BASE + timedelta(minutes=1)).isoformat(),
            "available_at": (BASE + timedelta(minutes=2)).isoformat(), "revision_id": "r1",
            "value": 1.0, "unit": "pct",
        }],
        "cutoffs": [{
            "symbol": "BTCUSDT", "market_timestamp": (BASE + timedelta(hours=1)).isoformat(),
            "market_available_at": (BASE + timedelta(hours=1, minutes=1)).isoformat(),
            "decision_at": (BASE + timedelta(hours=1, minutes=2)).isoformat(),
        }],
    }
    components = build_phase_h_components(data, knowledge_dir=ROOT / "knowledge")
    assert components["comparability"]["alignment"]["aligned_return_rows"] == 39
    assert components["event_alignment"]["alignment"]["aligned_rows"] == 1
    assert components["event_alignment"]["status"] == "VALID"


def test_invalid_manifest_fails_closed_without_fabricating_missing_components():
    data = manifest()
    del data["event_alignment"]
    with pytest.raises(ValueError, match="manifest keys invalid"):
        build_phase_h_integration_report(data, knowledge_dir=ROOT / "knowledge")


def test_runner_writes_atomic_json_artifact_to_requested_report_path(tmp_path):
    source = tmp_path / "input.json"
    target = tmp_path / "phase_h.json"
    source.write_text(json.dumps(manifest()), encoding="utf-8")
    result = run_phase_h_integration(source, target, knowledge_dir=ROOT / "knowledge")
    stored = json.loads(target.read_text(encoding="utf-8"))
    assert stored["input_sha256"] == result["input_sha256"]
    assert stored["generated_at"]
    assert stored["deployment_ready"] is False
    assert not target.with_name(target.name + ".tmp").exists()


def test_runner_refuses_database_named_output(tmp_path):
    source = tmp_path / "input.json"
    source.write_text(json.dumps(manifest()), encoding="utf-8")
    with pytest.raises(ValueError, match="dedicated JSON report"):
        run_phase_h_integration(source, tmp_path / "atlas.db", knowledge_dir=ROOT / "knowledge")


def test_optional_null_confidence_interval_is_preserved_without_inference():
    data = manifest()
    data["evidence"]["outcome"]["confidence_interval_95"] = None
    result = build_phase_h_integration_report(data, knowledge_dir=ROOT / "knowledge")
    assert result["status"] == "REVIEW_REQUIRED"
    report = result["components"]["evidence_quality"]["report"]
    assert report["status"] == "READY_FOR_HUMAN_REVIEW"
    assert report["passed"] is True


def test_unknown_uncertainty_fields_fail_closed():
    data = manifest()
    data["uncertainty"]["estimated_p_value"] = 0.01
    with pytest.raises(ValueError, match="uncertainty contains unknown fields"):
        build_phase_h_integration_report(data, knowledge_dir=ROOT / "knowledge")
