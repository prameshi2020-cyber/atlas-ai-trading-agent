"""Offline, file-driven orchestration for Phase H research intelligence.

This module consumes an explicit JSON manifest, calls the existing H1-H5
analysis APIs, and assembles H6. It has no database, network, broker, or
execution dependencies. Missing diagnostics remain NOT_RUN; nothing is inferred.
"""
from __future__ import annotations

from dataclasses import fields
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
from typing import Any, TypeVar

import pandas as pd

from app.analysis.research_evidence_quality import (
    DatasetLineageEvidence, StudyDesignEvidence, EmpiricalOutcomeEvidence,
    ResearchEvidencePacket, validate_research_evidence,
)
from app.analysis.cross_asset_comparability import (
    AssetMarketConvention, validate_cross_asset_comparability,
    normalize_close_prices, align_normalized_prices,
)
from app.analysis.point_in_time_event_alignment import (
    PointInTimeEvent, MarketDecisionCutoff, validate_event_timeline,
    align_events_asof_market_cutoffs,
)
from app.analysis.empirical_uncertainty import (
    bootstrap_confidence_interval, adjust_p_values, deflated_sharpe_ratio,
    probability_of_backtest_overfitting, estimate_effective_sample_size,
)
from app.analysis.evidence_advisor_bridge import build_evidence_advisor_bridge
from app.analysis.phase_h_unified_report import build_phase_h_unified_report

T = TypeVar("T")
_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_OUTPUT = _ROOT / "reports" / "research" / "phase_h_unified_latest.json"
_ALLOWED_TOP_LEVEL = {
    "schema_version", "evidence", "comparability", "event_alignment",
    "uncertainty", "advisor_bridge",
}


def _mapping(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError(f"{name} must be a JSON object")
    return value


def _parse_datetime(value: Any, name: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be an ISO-8601 timestamp")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{name} is not a valid ISO-8601 timestamp") from exc
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError(f"{name} must include a timezone offset")
    return result


def _dataclass_from_json(cls: type[T], raw: Any, name: str, *,
                         datetime_fields: tuple[str, ...] = (),
                         tuple_fields: tuple[str, ...] = ()) -> T:
    data = dict(_mapping(raw, name))
    allowed = {item.name for item in fields(cls)}
    extra = sorted(set(data) - allowed)
    if extra:
        raise ValueError(f"{name} contains unknown fields: {', '.join(extra)}")
    for key in datetime_fields:
        if key in data:
            data[key] = _parse_datetime(data[key], f"{name}.{key}")
    for key in tuple_fields:
        if key in data:
            if data[key] is None:
                continue
            if not isinstance(data[key], list):
                raise TypeError(f"{name}.{key} must be a JSON array")
            data[key] = tuple(data[key])
    try:
        return cls(**data)
    except TypeError as exc:
        raise ValueError(f"{name} is missing required fields or has invalid field types: {exc}") from exc


def _load_knowledge(knowledge_dir: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    names = ("claim_support_reviews.json", "entries.json", "sources.json")
    payloads = []
    for name in names:
        path = knowledge_dir / name
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"cannot load required claim-support registry {path.name}: {exc}") from exc
        payloads.append(_mapping(payload, f"knowledge/{name}"))
    return payloads[0], payloads[1], payloads[2]


def _build_evidence(raw: Any) -> dict[str, Any]:
    section = _mapping(raw, "evidence")
    extra = sorted(set(section) - {"dataset", "design", "outcome"})
    if extra:
        raise ValueError("evidence contains unknown fields: " + ", ".join(extra))
    dataset = _dataclass_from_json(
        DatasetLineageEvidence, section.get("dataset"), "evidence.dataset",
        datetime_fields=("start_at", "end_at", "retrieved_at"),
    )
    design = _dataclass_from_json(
        StudyDesignEvidence, section.get("design"), "evidence.design",
        datetime_fields=("train_start", "train_end", "test_start", "test_end"),
        tuple_fields=("falsification_controls",),
    )
    outcome = _dataclass_from_json(
        EmpiricalOutcomeEvidence, section.get("outcome"), "evidence.outcome",
        tuple_fields=("confidence_interval_95",),
    )
    return validate_research_evidence(ResearchEvidencePacket(dataset, design, outcome)).to_dict()


def _build_comparability(raw: Any) -> dict[str, Any]:
    section = _mapping(raw, "comparability")
    allowed = {"conventions", "target_currency", "price_history", "minimum_aligned_returns"}
    extra = sorted(set(section) - allowed)
    if extra:
        raise ValueError("comparability contains unknown fields: " + ", ".join(extra))
    rows = section.get("conventions")
    if not isinstance(rows, list):
        raise TypeError("comparability.conventions must be a JSON array")
    conventions = [
        _dataclass_from_json(
            AssetMarketConvention, row, f"comparability.conventions[{i}]",
            tuple_fields=("active_weekdays",),
        )
        for i, row in enumerate(rows)
    ]
    report = validate_cross_asset_comparability(
        conventions, target_currency=section.get("target_currency", "USD")
    )
    result: dict[str, Any] = {
        "status": report.status,
        "convention_report": report.to_dict(),
        "alignment": None,
        "warnings": list(report.warnings),
        "advisory_only": True,
        "execution_authority": "none",
    }
    history = section.get("price_history")
    if history is None:
        result["warnings"].append("No normalized price history supplied; exact cross-asset alignment was not run.")
        return result
    if not report.return_comparison_ready:
        result["warnings"].append("Price alignment skipped because market conventions are not return-comparison ready.")
        return result
    history = _mapping(history, "comparability.price_history")
    history_by_symbol = {str(key).strip().upper(): value for key, value in history.items()}
    if len(history_by_symbol) != len(history):
        raise ValueError("comparability.price_history contains duplicate normalized symbols")
    expected = {item.symbol.strip().upper() for item in conventions}
    supplied = set(history_by_symbol)
    if supplied != expected:
        raise ValueError("comparability.price_history must contain exactly the convention symbols")
    normalized = {}
    for convention in conventions:
        symbol_key = convention.symbol.strip().upper()
        item = _mapping(history_by_symbol[symbol_key], f"comparability.price_history.{symbol_key}")
        timestamps = item.get("timestamps")
        closes = item.get("closes")
        if not isinstance(timestamps, list) or not isinstance(closes, list) or len(timestamps) != len(closes):
            raise ValueError(f"price_history.{convention.symbol} requires equal timestamps and closes arrays")
        frame = pd.DataFrame({"timestamp": timestamps, "close": closes})
        fx_value = item.get("fx_rate_to_target")
        fx = fx_value
        if isinstance(fx_value, list):
            fx_timestamps = item.get("fx_timestamps", timestamps)
            if not isinstance(fx_timestamps, list) or len(fx_timestamps) != len(fx_value):
                raise ValueError(f"price_history.{convention.symbol}.fx_timestamps must match FX rates")
            fx = pd.Series(fx_value, index=pd.to_datetime(fx_timestamps, utc=True))
        normalized[convention.symbol] = normalize_close_prices(
            frame, convention, target_currency=section.get("target_currency", "USD"),
            fx_rate_to_target=fx,
        )
    aligned = align_normalized_prices(
        normalized, minimum_aligned_returns=section.get("minimum_aligned_returns", 30)
    )
    result["alignment"] = aligned.to_dict()
    return result


def _build_event_alignment(raw: Any) -> dict[str, Any]:
    section = _mapping(raw, "event_alignment")
    extra = sorted(set(section) - {"events", "cutoffs"})
    if extra:
        raise ValueError("event_alignment contains unknown fields: " + ", ".join(extra))
    event_rows, cutoff_rows = section.get("events"), section.get("cutoffs")
    if not isinstance(event_rows, list) or not isinstance(cutoff_rows, list):
        raise TypeError("event_alignment.events and event_alignment.cutoffs must be JSON arrays")
    if not event_rows or not cutoff_rows:
        return {
            "status": "NOT_RUN",
            "timeline": None,
            "alignment": None,
            "warnings": ["Events and decision cutoffs are both required; event alignment was not run."],
            "advisory_only": True, "execution_authority": "none",
        }
    events = [
        _dataclass_from_json(
            PointInTimeEvent, row, f"event_alignment.events[{i}]",
            datetime_fields=("event_time", "published_at", "available_at"),
        )
        for i, row in enumerate(event_rows)
    ]
    cutoffs = [
        _dataclass_from_json(
            MarketDecisionCutoff, row, f"event_alignment.cutoffs[{i}]",
            datetime_fields=("market_timestamp", "market_available_at", "decision_at"),
        )
        for i, row in enumerate(cutoff_rows)
    ]
    timeline = validate_event_timeline(events)
    result: dict[str, Any] = {
        "status": timeline.status,
        "timeline": timeline.to_dict(),
        "alignment": None,
        "warnings": list(timeline.warnings),
        "advisory_only": True,
        "execution_authority": "none",
    }
    if timeline.hard_failures:
        result["warnings"].append("As-of alignment skipped because event timeline validation is blocked.")
        return result
    aligned = align_events_asof_market_cutoffs(events, cutoffs)
    result["alignment"] = aligned.to_dict()
    return result


def _build_uncertainty(raw: Any) -> dict[str, Any]:
    section = _mapping(raw, "uncertainty")
    allowed = {"returns", "bootstrap", "trials", "benchmark_sharpe", "sample_unit", "max_lag", "p_values", "p_value_method", "returns_by_period", "max_splits"}
    extra = sorted(set(section) - allowed)
    if extra:
        raise ValueError("uncertainty contains unknown fields: " + ", ".join(extra))
    diagnostics: dict[str, Any] = {}
    warnings: list[str] = []
    returns = section.get("returns")
    if returns is not None:
        if not isinstance(returns, list):
            raise TypeError("uncertainty.returns must be a JSON array")
        if "bootstrap" in section:
            config = _mapping(section["bootstrap"], "uncertainty.bootstrap")
            diagnostics["bootstrap"] = bootstrap_confidence_interval(returns, **config).to_dict()
        if "trials" in section:
            diagnostics["deflated_sharpe"] = deflated_sharpe_ratio(
                returns, trials=section["trials"],
                benchmark_sharpe=section.get("benchmark_sharpe", 0.0),
            ).to_dict()
        if "sample_unit" in section:
            diagnostics["effective_sample"] = estimate_effective_sample_size(
                returns, sample_unit=section["sample_unit"],
                max_lag=section.get("max_lag"),
            ).to_dict()
    elif any(key in section for key in ("bootstrap", "trials", "sample_unit")):
        raise ValueError("uncertainty diagnostics require the underlying returns array")
    if "p_values" in section:
        if not isinstance(section["p_values"], list):
            raise TypeError("uncertainty.p_values must be a JSON array")
        diagnostics["multiple_testing"] = {
            "method": section.get("p_value_method", "holm"),
            "raw_p_values": section["p_values"],
            "adjusted_p_values": list(adjust_p_values(
                section["p_values"], method=section.get("p_value_method", "holm")
            )),
            "advisory_only": True, "execution_authority": "none",
        }
    if "returns_by_period" in section:
        if not isinstance(section["returns_by_period"], list):
            raise TypeError("uncertainty.returns_by_period must be a JSON array")
        diagnostics["pbo"] = probability_of_backtest_overfitting(
            section["returns_by_period"], max_splits=section.get("max_splits", 10000)
        ).to_dict()
    if not diagnostics:
        warnings.append("No raw return series, p-values, or candidate-period matrix supplied; uncertainty diagnostics were not run.")
    return {
        "status": "DIAGNOSTICS_PRESENT_NOT_A_GATE" if diagnostics else "NOT_RUN",
        "diagnostics": diagnostics,
        "warnings": warnings,
        "advisory_only": True,
        "execution_authority": "none",
    }


def build_phase_h_components(
    manifest: dict[str, Any], *, knowledge_dir: str | Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Build the five real Phase H component reports from an explicit manifest."""
    manifest = _mapping(manifest, "manifest")
    extra = sorted(set(manifest) - _ALLOWED_TOP_LEVEL)
    missing = sorted(_ALLOWED_TOP_LEVEL - set(manifest))
    if extra or missing:
        raise ValueError(f"manifest keys invalid; missing={missing}, unknown={extra}")
    if manifest.get("schema_version") != 1:
        raise ValueError("manifest.schema_version must equal 1")

    evidence = _build_evidence(manifest["evidence"])
    comparability = _build_comparability(manifest["comparability"])
    event_alignment = _build_event_alignment(manifest["event_alignment"])
    uncertainty = _build_uncertainty(manifest["uncertainty"])
    bridge_input = _mapping(manifest["advisor_bridge"], "advisor_bridge")
    bridge_extra = sorted(set(bridge_input) - {"claims", "uncertainty"})
    if bridge_extra:
        raise ValueError("advisor_bridge contains unknown fields: " + ", ".join(bridge_extra))
    claims = bridge_input.get("claims")
    if not isinstance(claims, list):
        raise TypeError("advisor_bridge.claims must be a JSON array")
    evidence_status = evidence.get("status")
    gate_status_by_evidence_status = {
        "READY_FOR_HUMAN_REVIEW": "PASS",
        "BLOCKED": "BLOCKED",
        "INSUFFICIENT_EVIDENCE": "REVIEW_REQUIRED",
        "REVIEW_REQUIRED": "REVIEW_REQUIRED",
    }
    try:
        gate_status = gate_status_by_evidence_status[evidence_status]
    except KeyError as exc:
        raise ValueError(f"unsupported research evidence status: {evidence_status!r}") from exc
    root = Path(knowledge_dir) if knowledge_dir is not None else _ROOT / "knowledge"
    reviews, entries, sources = _load_knowledge(root)
    bridge = build_evidence_advisor_bridge(
        claims,
        research_gate={"status": gate_status},
        reviews_payload=reviews,
        entries_payload=entries,
        sources_payload=sources,
        uncertainty=bridge_input.get("uncertainty"),
    ).to_dict()
    return {
        "evidence_quality": evidence,
        "comparability": comparability,
        "event_alignment": event_alignment,
        "uncertainty": uncertainty,
        "advisor_bridge": bridge,
    }


def build_phase_h_integration_report(
    manifest: dict[str, Any], *, knowledge_dir: str | Path | None = None,
) -> dict[str, Any]:
    components = build_phase_h_components(manifest, knowledge_dir=knowledge_dir)
    return build_phase_h_unified_report(components)


def run_phase_h_integration(
    input_path: str | Path,
    output_path: str | Path = _DEFAULT_OUTPUT,
    *,
    knowledge_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Run offline integration and atomically write one JSON report artifact."""
    source = Path(input_path).resolve()
    target = Path(output_path).resolve()
    if source == target:
        raise ValueError("input and output paths must differ")
    if target.suffix.lower() != ".json" or target.name.lower() in {"atlas.db", "market_feed.sqlite"}:
        raise ValueError("output must be a dedicated JSON report path")
    raw_bytes = source.read_bytes()
    manifest = json.loads(raw_bytes.decode("utf-8"))
    report = build_phase_h_integration_report(manifest, knowledge_dir=knowledge_dir)
    report["generated_at"] = datetime.now(timezone.utc).isoformat()
    report["input_sha256"] = hashlib.sha256(raw_bytes).hexdigest()
    encoded = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    try:
        temporary.write_text(encoded, encoding="utf-8")
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()
    return report


DEFAULT_PHASE_H_INPUT_PATH = _ROOT / "reports" / "research" / "phase_h_input_latest.json"
DEFAULT_PHASE_H_OUTPUT_PATH = _DEFAULT_OUTPUT
