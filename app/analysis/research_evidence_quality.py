from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import math
import re
from typing import Any


_VALID_ASSET_CLASSES = frozenset({"CRYPTO", "FX", "GOLD", "STOCKS"})
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_TIMEFRAME = re.compile(r"^[1-9][0-9]*[mhdw]$")


def _aware(value: datetime | None) -> bool:
    return (
        isinstance(value, datetime)
        and value.tzinfo is not None
        and value.utcoffset() is not None
    )


def _finite(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _nonempty_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


@dataclass(frozen=True, slots=True)
class DatasetLineageEvidence:
    """Immutable lineage and point-in-time claims for one research dataset."""

    symbol: str
    asset_class: str
    timeframe: str
    source: str
    dataset_sha256: str
    row_count: int
    start_at: datetime
    end_at: datetime
    retrieved_at: datetime
    point_in_time_verified: bool
    point_in_time_method: str
    revision_policy: str
    source_verification: str = "unknown"
    duplicate_timestamps: int = 0
    out_of_order_transitions: int = 0
    missing_ratio: float = 0.0
    gap_count: int = 0


@dataclass(frozen=True, slots=True)
class StudyDesignEvidence:
    """Predeclared study design; this is protocol metadata, not a trading signal."""

    hypothesis_id: str
    hypothesis: str
    benchmark: str
    train_start: datetime
    train_end: datetime
    test_start: datetime
    test_end: datetime
    walk_forward_windows: int
    holdout_untouched: bool
    costs_included: bool
    cost_model: str
    candidates_tested: int = 1
    multiple_testing_method: str = ""
    preregistered: bool = False
    falsification_controls: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EmpiricalOutcomeEvidence:
    """Out-of-sample results with explicit net-of-costs semantics."""

    sample_size: int
    sample_unit: str
    out_of_sample_net_return_pct: float
    benchmark_net_return_pct: float
    max_drawdown_pct: float
    sharpe_ratio: float | None = None
    confidence_interval_95: tuple[float, float] | None = None
    p_value: float | None = None
    adjusted_p_value: float | None = None


@dataclass(frozen=True, slots=True)
class ResearchEvidencePacket:
    """Complete evidence packet assessed by the deterministic quality gate."""

    dataset: DatasetLineageEvidence
    design: StudyDesignEvidence
    outcome: EmpiricalOutcomeEvidence


@dataclass(frozen=True, slots=True)
class ResearchEvidenceQualityReport:
    status: str
    passed: bool
    ready_for_human_review: bool
    hard_failures: tuple[str, ...]
    warnings: tuple[str, ...]
    checks: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "passed": self.passed,
            "ready_for_human_review": self.ready_for_human_review,
            "hard_failure_count": len(self.hard_failures),
            "warning_count": len(self.warnings),
            "hard_failures": list(self.hard_failures),
            "warnings": list(self.warnings),
            "checks": list(self.checks),
            "interpretation": (
                "Protocol readiness only. This report does not prove that a hypothesis is true, "
                "that an effect is causal, or that a strategy is suitable for deployment."
            ),
            "advisory_only": True,
            "execution_authority": "none",
        }


def validate_research_evidence(
    packet: ResearchEvidencePacket,
    *,
    minimum_sample_size: int = 30,
    maximum_missing_ratio: float = 0.01,
) -> ResearchEvidenceQualityReport:
    """Validate empirical study quality without I/O, network, or mutable state.

    Hard failures block the packet. Warnings require human review. A passing
    result means only that the supplied protocol and metadata meet this
    validator's declared checks; it is not a statistical significance test.
    """
    if not isinstance(packet, ResearchEvidencePacket):
        raise TypeError("packet must be a ResearchEvidencePacket")
    if isinstance(minimum_sample_size, bool) or not isinstance(minimum_sample_size, int) or minimum_sample_size < 1:
        raise ValueError("minimum_sample_size must be an integer >= 1")
    if not _finite(maximum_missing_ratio) or not 0.0 <= float(maximum_missing_ratio) <= 1.0:
        raise ValueError("maximum_missing_ratio must be within [0, 1]")
    if not all(isinstance(item, expected) for item, expected in (
        (packet.dataset, DatasetLineageEvidence),
        (packet.design, StudyDesignEvidence),
        (packet.outcome, EmpiricalOutcomeEvidence),
    )):
        raise TypeError("packet dataset, design, and outcome must use their declared evidence types")

    data, design, outcome = packet.dataset, packet.design, packet.outcome
    failures: list[str] = []
    warnings: list[str] = []
    checks: list[dict[str, Any]] = []

    def check(name: str, passed: bool, detail: str, *, warning: bool = False) -> None:
        checks.append({"id": name, "passed": bool(passed), "detail": detail})
        if not passed:
            (warnings if warning else failures).append(f"{name}: {detail}")

    check("symbol", _nonempty_text(data.symbol), "symbol must be non-empty")
    check("asset_class", isinstance(data.asset_class, str) and data.asset_class in _VALID_ASSET_CLASSES, "asset_class must be CRYPTO, FX, GOLD, or STOCKS")
    check("timeframe", isinstance(data.timeframe, str) and bool(_TIMEFRAME.fullmatch(data.timeframe)), "timeframe must use a positive m/h/d/w interval")
    check("source", _nonempty_text(data.source), "dataset source must be identified")
    check("dataset_fingerprint", isinstance(data.dataset_sha256, str) and bool(_SHA256.fullmatch(data.dataset_sha256)), "dataset_sha256 must be a lowercase SHA-256 digest")
    check("row_count", isinstance(data.row_count, int) and not isinstance(data.row_count, bool) and data.row_count > 0, "row_count must be a positive integer")

    timestamps = {
        "start_at": data.start_at,
        "end_at": data.end_at,
        "retrieved_at": data.retrieved_at,
        "train_start": design.train_start,
        "train_end": design.train_end,
        "test_start": design.test_start,
        "test_end": design.test_end,
    }
    timestamps_aware = all(_aware(value) for value in timestamps.values())
    check("timezone_aware_timestamps", timestamps_aware, "all dataset and study timestamps must be timezone-aware")
    if timestamps_aware:
        check("dataset_time_order", data.start_at < data.end_at <= data.retrieved_at, "dataset range must be ordered and end no later than retrieval")
        check("training_time_order", design.train_start < design.train_end, "training interval must have positive duration")
        check("test_time_order", design.test_start < design.test_end, "test interval must have positive duration")
        check("chronological_split", design.train_end <= design.test_start, "training data must end before the out-of-sample test begins")
        check("dataset_covers_study", data.start_at <= design.train_start and design.test_end <= data.end_at, "dataset must cover the complete train and test intervals")

    check("point_in_time", data.point_in_time_verified is True and _nonempty_text(data.point_in_time_method), "point-in-time availability must be verified with a documented method")
    check("revision_policy", _nonempty_text(data.revision_policy), "dataset revision policy must be explicit")
    check("duplicate_timestamps", isinstance(data.duplicate_timestamps, int) and not isinstance(data.duplicate_timestamps, bool) and data.duplicate_timestamps == 0, "duplicate timestamp count must be zero")
    check("chronological_data", isinstance(data.out_of_order_transitions, int) and not isinstance(data.out_of_order_transitions, bool) and data.out_of_order_transitions == 0, "out-of-order timestamp transitions must be zero")
    valid_gap_count = isinstance(data.gap_count, int) and not isinstance(data.gap_count, bool) and data.gap_count >= 0
    check("gap_count", valid_gap_count, "gap_count must be a non-negative integer")
    if valid_gap_count and data.gap_count > 0:
        warnings.append(f"data_gaps: {data.gap_count} timestamp gaps were recorded; confirm their treatment is appropriate for this study")
    check("missing_data_ratio", _finite(data.missing_ratio) and 0.0 <= float(data.missing_ratio) <= float(maximum_missing_ratio), f"missing_ratio must be finite and <= {maximum_missing_ratio:.4f}")
    source_verified = isinstance(data.source_verification, str) and data.source_verification == "verified"
    check("source_verification", source_verified, "source identity or reachability is not verified", warning=True)
    if not source_verified:
        warnings.append("source_verification_scope: source identity or reachability has not been fully verified; claim support is not inferred")

    check("hypothesis_id", _nonempty_text(design.hypothesis_id), "hypothesis_id must be non-empty")
    check("hypothesis", _nonempty_text(design.hypothesis), "hypothesis must be explicit and falsifiable")
    check("benchmark", _nonempty_text(design.benchmark), "a named benchmark is required")
    check("walk_forward_windows", isinstance(design.walk_forward_windows, int) and not isinstance(design.walk_forward_windows, bool) and design.walk_forward_windows >= 2, "at least two out-of-sample walk-forward windows are required")
    check("untouched_holdout", design.holdout_untouched is True, "final holdout must remain untouched until model selection is complete")
    check("transaction_costs", design.costs_included is True and _nonempty_text(design.cost_model), "fees, spread, slippage, and other material costs need an explicit model")
    valid_candidate_count = isinstance(design.candidates_tested, int) and not isinstance(design.candidates_tested, bool) and design.candidates_tested >= 1
    check("candidate_count", valid_candidate_count, "candidates_tested must be a positive integer")
    if valid_candidate_count and design.candidates_tested > 1:
        check("multiple_testing", _nonempty_text(design.multiple_testing_method), "multiple candidate tests require a documented correction or control method")
    check("preregistration", design.preregistered is True, "study was not preregistered; selection and researcher degrees of freedom need review", warning=True)
    controls_valid = isinstance(design.falsification_controls, (tuple, list))
    controls = {item.strip().lower() for item in design.falsification_controls if isinstance(item, str)} if controls_valid else set()
    check("falsification_controls", controls_valid and bool(controls & {"negative_control", "placebo", "permutation"}) and bool(controls & {"benchmark", "naive_baseline"}), "include at least one negative/placebo/permutation control and one benchmark or naive baseline", warning=True)

    check("sample_unit", isinstance(outcome.sample_unit, str) and outcome.sample_unit in {"trades", "independent_returns", "events", "observations"}, "sample_unit must identify the independent evaluation unit")
    sample_valid = isinstance(outcome.sample_size, int) and not isinstance(outcome.sample_size, bool) and outcome.sample_size >= 0
    sample_sufficient = sample_valid and outcome.sample_size >= minimum_sample_size
    check("sample_size", sample_sufficient, f"sample_size must be an integer >= {minimum_sample_size}", warning=True)
    check("oos_net_return", _finite(outcome.out_of_sample_net_return_pct), "out-of-sample net return must be finite")
    check("benchmark_return", _finite(outcome.benchmark_net_return_pct), "benchmark return must be finite")
    check("max_drawdown", _finite(outcome.max_drawdown_pct) and float(outcome.max_drawdown_pct) >= 0.0, "max_drawdown_pct must be finite and non-negative")
    check("sharpe_ratio", outcome.sharpe_ratio is None or _finite(outcome.sharpe_ratio), "Sharpe ratio must be finite when supplied")
    if outcome.confidence_interval_95 is not None:
        ci = outcome.confidence_interval_95
        check("confidence_interval", isinstance(ci, tuple) and len(ci) == 2 and _finite(ci[0]) and _finite(ci[1]) and ci[0] <= ci[1], "95% confidence interval must contain two finite ordered bounds")
    if outcome.p_value is not None:
        check("p_value", _finite(outcome.p_value) and 0.0 <= float(outcome.p_value) <= 1.0, "p_value must be within [0, 1]")
    if outcome.adjusted_p_value is not None:
        check("adjusted_p_value", _finite(outcome.adjusted_p_value) and 0.0 <= float(outcome.adjusted_p_value) <= 1.0, "adjusted_p_value must be within [0, 1]")
    if outcome.confidence_interval_95 is None and outcome.p_value is None:
        warnings.append("uncertainty_estimate: neither a confidence interval nor a p-value was supplied; uncertainty remains unquantified")
    if valid_candidate_count and design.candidates_tested > 1 and outcome.p_value is not None and outcome.adjusted_p_value is None:
        warnings.append("adjusted_significance: multiple candidates were tested but no adjusted p-value was supplied")

    if failures:
        status = "BLOCKED"
    elif not sample_sufficient:
        status = "INSUFFICIENT_EVIDENCE"
    elif warnings:
        status = "REVIEW_REQUIRED"
    else:
        status = "READY_FOR_HUMAN_REVIEW"

    ready = status == "READY_FOR_HUMAN_REVIEW"
    return ResearchEvidenceQualityReport(
        status=status,
        passed=not failures,
        ready_for_human_review=ready,
        hard_failures=tuple(failures),
        warnings=tuple(warnings),
        checks=tuple(checks),
    )
