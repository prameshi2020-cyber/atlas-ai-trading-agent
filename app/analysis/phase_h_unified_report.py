"""Unified Phase H report assembly.

This is a deterministic presentation layer, not a composite score or deployment gate.
It preserves each component report and keeps evidence, comparability, chronology,
statistical uncertainty, and reviewed claim support as separate dimensions.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
import json
import math
from typing import Any

_COMPONENTS = (
    "evidence_quality",
    "comparability",
    "event_alignment",
    "uncertainty",
    "advisor_bridge",
)
_BLOCKED = {"BLOCKED", "FAILED", "INVALID", "BLOCKED_BY_RESEARCH_QUALITY_GATE"}


def _validate_json_value(value: Any, *, path: str = "report", depth: int = 0) -> Any:
    if depth > 12:
        raise ValueError(f"{path} exceeds maximum nesting depth")
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path} contains a non-finite number")
        return value
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError(f"{path} contains a non-string or empty key")
            result[key] = _validate_json_value(item, path=f"{path}.{key}", depth=depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [_validate_json_value(item, path=f"{path}[{index}]", depth=depth + 1) for index, item in enumerate(value)]
    raise TypeError(f"{path} contains a non-JSON value: {type(value).__name__}")


def _component_status(name: str, report: Mapping[str, Any]) -> str:
    if name == "advisor_bridge":
        status = report.get("overall_evidence_status")
        if status == "BLOCKED_BY_RESEARCH_QUALITY_GATE":
            return "BLOCKED"
        if status == "DIRECT_SUPPORT_REVIEWED":
            return "DIRECT_SUPPORT_REVIEWED"
        return "REVIEW_REQUIRED"
    status = report.get("status")
    if isinstance(status, str) and status.strip():
        normalized = status.strip().upper()
        if normalized in _BLOCKED:
            return "BLOCKED"
        return normalized
    if name == "uncertainty":
        return "DIAGNOSTICS_PRESENT_NOT_A_GATE"
    return "STATUS_NOT_REPORTED"


def build_phase_h_unified_report(component_reports: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Build a strict JSON report from the five Phase H component reports.

    All five component reports are required. No aggregate score is calculated and
    the resulting report never claims deployment or trading readiness.
    """
    if not isinstance(component_reports, Mapping):
        raise TypeError("component_reports must be a mapping")
    missing = sorted(set(_COMPONENTS) - set(component_reports))
    extra = sorted(set(component_reports) - set(_COMPONENTS))
    if missing:
        raise ValueError("missing Phase H component reports: " + ", ".join(missing))
    if extra:
        raise ValueError("unknown Phase H component reports: " + ", ".join(extra))

    sections: dict[str, Any] = {}
    warnings: list[str] = []
    statuses: dict[str, str] = {}
    for name in _COMPONENTS:
        raw = component_reports[name]
        if not isinstance(raw, Mapping):
            raise TypeError(f"{name} report must be a mapping")
        clean = _validate_json_value(raw, path=name)
        statuses[name] = _component_status(name, clean)
        if clean.get("advisory_only") is False:
            raise ValueError(f"{name} report violates advisory_only boundary")
        if clean.get("execution_authority") not in (None, "none"):
            raise ValueError(f"{name} report has non-none execution authority")
        if clean.get("advisory_only") is not True:
            warnings.append(f"{name}: advisory_only marker is absent; inspect component contract.")
        if clean.get("execution_authority") != "none":
            warnings.append(f"{name}: execution_authority marker is absent; inspect component contract.")
        sections[name] = {
            "status": statuses[name],
            "report": clean,
        }

    bridge = sections["advisor_bridge"]["report"]
    claim_rows = bridge.get("claim_assessments", [])
    if not isinstance(claim_rows, list):
        raise ValueError("advisor_bridge.claim_assessments must be a list")
    claim_counts = Counter()
    for index, claim in enumerate(claim_rows):
        if not isinstance(claim, Mapping) or not isinstance(claim.get("status"), str):
            raise ValueError(f"advisor_bridge.claim_assessments[{index}] requires a status")
        claim_counts[claim["status"]] += 1

    blocked = any(status == "BLOCKED" for status in statuses.values())
    phase_status = "BLOCKED" if blocked else "REVIEW_REQUIRED"
    warnings.extend([
        "Phase H is a research-intelligence layer, not a deployment or trading-readiness certification.",
        "Component statuses are not interchangeable and are not combined into a scalar score.",
        "The uncertainty component is diagnostic, not a pass/fail gate.",
        "Claim-support review applies only to exact narrow claims in the reviewed ledger; it does not certify every registry entry.",
    ])
    if statuses["uncertainty"] == "DIAGNOSTICS_PRESENT_NOT_A_GATE":
        warnings.append("Uncertainty report did not declare a gate status; diagnostics are preserved without inferring a pass.")
    if statuses["advisor_bridge"] == "DIRECT_SUPPORT_REVIEWED":
        warnings.append("Direct support is limited to exact reviewed claims and does not imply market edge, causality, or investment suitability.")

    result = {
        "schema_version": 1,
        "report_type": "phase_h_unified_research_intelligence",
        "status": phase_status,
        "advisory_only": True,
        "execution_authority": "none",
        "deployment_ready": False,
        "composite_score": None,
        "component_statuses": statuses,
        "components": sections,
        "claim_support_summary": {
            "claim_count": len(claim_rows),
            "status_counts": dict(sorted(claim_counts.items())),
        },
        "warnings": list(dict.fromkeys(warnings)),
        "interpretation": (
            "This report assembles independent Phase H outputs for inspection. "
            "A BLOCKED component blocks the report; otherwise the result remains "
            "REVIEW_REQUIRED because this research layer does not certify deployment readiness."
        ),
    }
    json.dumps(result, ensure_ascii=False, allow_nan=False)
    return result
