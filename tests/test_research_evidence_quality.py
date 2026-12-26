from __future__ import annotations

import ast
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path

import pytest

from app.analysis.research_evidence_quality import (
    DatasetLineageEvidence,
    EmpiricalOutcomeEvidence,
    ResearchEvidencePacket,
    StudyDesignEvidence,
    validate_research_evidence,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, tzinfo=UTC)


def packet() -> ResearchEvidencePacket:
    dataset = DatasetLineageEvidence(
        symbol="BTCUSDT",
        asset_class="CRYPTO",
        timeframe="1h",
        source="licensed historical exchange candles",
        dataset_sha256="a" * 64,
        row_count=5000,
        start_at=T0,
        end_at=T0 + timedelta(days=180),
        retrieved_at=T0 + timedelta(days=181),
        point_in_time_verified=True,
        point_in_time_method="bar close timestamp plus immutable source snapshot",
        revision_policy="latest-revision excluded; original snapshots retained",
        source_verification="verified",
        duplicate_timestamps=0,
        out_of_order_transitions=0,
        missing_ratio=0.002,
        gap_count=0,
    )
    design = StudyDesignEvidence(
        hypothesis_id="btc_trend_001",
        hypothesis="A trend filter improves net out-of-sample returns versus buy-and-hold across rolling market regimes.",
        benchmark="BTC buy-and-hold over identical test intervals",
        train_start=T0 + timedelta(days=1),
        train_end=T0 + timedelta(days=90),
        test_start=T0 + timedelta(days=90),
        test_end=T0 + timedelta(days=180),
        walk_forward_windows=6,
        holdout_untouched=True,
        costs_included=True,
        cost_model="maker/taker fees, spread, adverse slippage and funding",
        candidates_tested=3,
        multiple_testing_method="Holm-Bonferroni",
        preregistered=True,
        falsification_controls=("negative_control", "benchmark"),
    )
    outcome = EmpiricalOutcomeEvidence(
        sample_size=120,
        sample_unit="trades",
        out_of_sample_net_return_pct=8.5,
        benchmark_net_return_pct=5.1,
        max_drawdown_pct=12.4,
        sharpe_ratio=1.1,
        confidence_interval_95=(1.2, 6.8),
        p_value=0.03,
        adjusted_p_value=0.08,
    )
    return ResearchEvidencePacket(dataset=dataset, design=design, outcome=outcome)


def test_complete_evidence_packet_is_ready_only_for_human_review():
    report = validate_research_evidence(packet())
    assert report.status == "READY_FOR_HUMAN_REVIEW"
    assert report.passed is True
    assert report.ready_for_human_review is True
    payload = report.to_dict()
    assert payload["advisory_only"] is True
    assert payload["execution_authority"] == "none"
    assert "does not prove" in payload["interpretation"]
    json.dumps(payload, allow_nan=False)


def test_overlapping_train_and_test_periods_are_blocked():
    p = packet()
    bad = replace(p.design, train_end=p.design.test_start + timedelta(days=1))
    report = validate_research_evidence(replace(p, design=bad))
    assert report.status == "BLOCKED"
    assert any("chronological_split" in item for item in report.hard_failures)


def test_unverified_point_in_time_history_is_blocked():
    p = packet()
    report = validate_research_evidence(replace(
        p,
        dataset=replace(p.dataset, point_in_time_verified=False, point_in_time_method=""),
    ))
    assert report.status == "BLOCKED"
    assert any("point_in_time" in item for item in report.hard_failures)


@pytest.mark.parametrize(
    ("field", "value", "expected_check"),
    [
        ("duplicate_timestamps", 1, "duplicate_timestamps"),
        ("out_of_order_transitions", 1, "chronological_data"),
        ("missing_ratio", 0.02, "missing_data_ratio"),
        ("revision_policy", "", "revision_policy"),
        ("dataset_sha256", "not-a-hash", "dataset_fingerprint"),
    ],
)
def test_data_lineage_defects_block_the_packet(field, value, expected_check):
    p = packet()
    report = validate_research_evidence(replace(
        p,
        dataset=replace(p.dataset, **{field: value}),
    ))
    assert report.status == "BLOCKED"
    assert any(expected_check in item for item in report.hard_failures)


def test_costs_and_multiple_testing_are_required_for_multi_candidate_studies():
    p = packet()
    bad_design = replace(
        p.design,
        costs_included=False,
        cost_model="",
        multiple_testing_method="",
    )
    report = validate_research_evidence(replace(p, design=bad_design))
    assert report.status == "BLOCKED"
    assert any("transaction_costs" in item for item in report.hard_failures)
    assert any("multiple_testing" in item for item in report.hard_failures)


def test_small_samples_are_insufficient_not_misreported_as_pass():
    p = packet()
    report = validate_research_evidence(replace(
        p,
        outcome=replace(p.outcome, sample_size=12),
    ))
    assert report.status == "INSUFFICIENT_EVIDENCE"
    assert report.passed is True
    assert report.ready_for_human_review is False
    assert any("sample_size" in item for item in report.warnings)


def test_unknown_source_verification_requires_human_review():
    p = packet()
    report = validate_research_evidence(replace(
        p,
        dataset=replace(p.dataset, source_verification="unknown"),
    ))
    assert report.status == "REVIEW_REQUIRED"
    assert report.passed is True
    assert report.ready_for_human_review is False
    assert any("source_verification_scope" in item for item in report.warnings)


def test_missing_preregistration_and_falsification_controls_require_review():
    p = packet()
    report = validate_research_evidence(replace(
        p,
        design=replace(p.design, preregistered=False, falsification_controls=()),
    ))
    assert report.status == "REVIEW_REQUIRED"
    assert any("preregistration" in item for item in report.warnings)
    assert any("falsification_controls" in item for item in report.warnings)


def test_non_finite_or_invalid_statistical_metrics_are_blocked():
    p = packet()
    report = validate_research_evidence(replace(
        p,
        outcome=replace(
            p.outcome,
            out_of_sample_net_return_pct=math.nan,
            max_drawdown_pct=-1.0,
            p_value=1.5,
            confidence_interval_95=(4.0, 2.0),
        ),
    ))
    assert report.status == "BLOCKED"
    assert any("oos_net_return" in item for item in report.hard_failures)
    assert any("max_drawdown" in item for item in report.hard_failures)
    assert any("p_value" in item for item in report.hard_failures)
    assert any("confidence_interval" in item for item in report.hard_failures)


def test_naive_timestamps_are_blocked():
    p = packet()
    report = validate_research_evidence(replace(
        p,
        dataset=replace(p.dataset, start_at=datetime(2026, 1, 1)),
    ))
    assert report.status == "BLOCKED"
    assert any("timezone_aware_timestamps" in item for item in report.hard_failures)


def test_dataset_must_cover_the_complete_study_window():
    p = packet()
    report = validate_research_evidence(replace(
        p,
        design=replace(p.design, test_end=p.dataset.end_at + timedelta(days=1)),
    ))
    assert report.status == "BLOCKED"
    assert any("dataset_covers_study" in item for item in report.hard_failures)


def test_invalid_configuration_and_packet_shapes_fail_closed():
    with pytest.raises(TypeError):
        validate_research_evidence({})
    with pytest.raises(ValueError, match="minimum_sample_size"):
        validate_research_evidence(packet(), minimum_sample_size=0)
    with pytest.raises(ValueError, match="maximum_missing_ratio"):
        validate_research_evidence(packet(), maximum_missing_ratio=1.1)
    with pytest.raises(TypeError, match="declared evidence types"):
        validate_research_evidence(ResearchEvidencePacket(dataset={}, design=packet().design, outcome=packet().outcome))


def test_module_has_no_network_or_execution_imports():
    path = Path(__file__).resolve().parents[1] / "app" / "analysis" / "research_evidence_quality.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    forbidden = (
        "app.trading",
        "app.risk",
        "app.strategy",
        "requests",
        "httpx",
        "aiohttp",
        "ccxt",
        "socket",
        "urllib.request",
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported = [node.module]
        else:
            continue
        assert not any(name == prefix or name.startswith(prefix + ".") for name in imported for prefix in forbidden)


def test_invalid_sample_unit_fails_closed_without_type_error():
    p = packet()
    report = validate_research_evidence(replace(p, outcome=replace(p.outcome, sample_unit=["bars"])))
    assert report.status == "BLOCKED"
    assert any("sample_unit" in item for item in report.hard_failures)

def test_recorded_data_gaps_are_disclosed_as_review_warning():
    p = packet()
    report = validate_research_evidence(replace(p, dataset=replace(p.dataset, gap_count=9)))
    assert report.status == "REVIEW_REQUIRED"
    assert any("data_gaps" in item for item in report.warnings)
