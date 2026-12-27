"""Deterministic bridge from research claims to reviewed evidence.

This module never generates claims, infers source support, or grants execution authority.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from typing import Any

from app.knowledge.claim_support import validate_claim_support_reviews

_GATE_STATUSES = {"PASS", "BLOCKED", "REVIEW_REQUIRED", "NOT_RUN"}
_OUTCOMES = {"supports", "partial_support", "does_not_support", "contradicts"}


@dataclass(frozen=True, slots=True)
class ClaimEvidenceAssessment:
    claim_id: str
    text: str
    status: str
    review_id: str | None
    source_ids: tuple[str, ...]
    outcomes: tuple[str, ...]
    explanation: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "text": self.text,
            "status": self.status,
            "review_id": self.review_id,
            "source_ids": list(self.source_ids),
            "outcomes": list(self.outcomes),
            "explanation": self.explanation,
        }


@dataclass(frozen=True, slots=True)
class EvidenceAdvisorBridgeReport:
    research_gate_status: str
    overall_evidence_status: str
    claim_assessments: tuple[ClaimEvidenceAssessment, ...]
    source_references: tuple[dict[str, str], ...]
    uncertainty: dict[str, Any]
    limitations: tuple[str, ...]
    advisory_only: bool = True
    execution_authority: str = "none"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "advisory_only": True,
            "execution_authority": "none",
            "research_gate_status": self.research_gate_status,
            "overall_evidence_status": self.overall_evidence_status,
            "claim_count": len(self.claim_assessments),
            "claim_assessments": [item.to_dict() for item in self.claim_assessments],
            "source_references": [dict(item) for item in self.source_references],
            "uncertainty": dict(self.uncertainty),
            "limitations": list(self.limitations),
        }


def _clean_uncertainty(value: Any, *, depth: int = 0) -> Any:
    if depth > 8:
        raise ValueError("uncertainty metadata exceeds maximum nesting depth")
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("uncertainty metadata must contain only finite numbers")
        return value
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError("uncertainty metadata keys must be non-empty strings")
            cleaned[key] = _clean_uncertainty(item, depth=depth + 1)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_clean_uncertainty(item, depth=depth + 1) for item in value]
    raise TypeError("uncertainty metadata must contain JSON-compatible values")


def build_evidence_advisor_bridge(
    claims: Sequence[Mapping[str, Any]],
    *,
    research_gate: Mapping[str, Any],
    reviews_payload: Mapping[str, Any],
    entries_payload: Mapping[str, Any],
    sources_payload: Mapping[str, Any],
    uncertainty: Mapping[str, Any] | None = None,
) -> EvidenceAdvisorBridgeReport:
    """Attach exact, reviewed source assessments to claims without extrapolation.

    A review can support a claim only when review_id and claim text match exactly.
    Claimed source IDs must be a subset of the sources actually assessed in that
    review. No semantic similarity or citation-presence heuristic is used.
    """
    if isinstance(claims, (str, bytes)) or not isinstance(claims, Sequence):
        raise TypeError("claims must be a sequence of claim mappings")
    if not isinstance(research_gate, Mapping):
        raise TypeError("research_gate must be a mapping")
    gate_status = research_gate.get("status")
    if gate_status not in _GATE_STATUSES:
        raise ValueError(f"research_gate.status must be one of {sorted(_GATE_STATUSES)}")

    ledger = validate_claim_support_reviews(reviews_payload, entries_payload, sources_payload)
    if not ledger.valid:
        raise ValueError("claim-support ledger is invalid: " + "; ".join(ledger.issues))

    source_rows = sources_payload.get("sources", [])
    source_map = {row["id"]: row for row in source_rows}
    review_rows = reviews_payload.get("reviews", [])
    review_map = {row["id"]: row for row in review_rows if row.get("status") == "reviewed"}
    assessments: list[ClaimEvidenceAssessment] = []
    seen_claim_ids: set[str] = set()
    cited_source_ids: set[str] = set()

    for index, raw in enumerate(claims):
        if not isinstance(raw, Mapping):
            raise TypeError(f"claims[{index}] must be a mapping")
        claim_id = raw.get("claim_id")
        text = raw.get("text")
        if not isinstance(claim_id, str) or not claim_id.strip():
            raise ValueError(f"claims[{index}].claim_id must be non-empty text")
        if claim_id in seen_claim_ids:
            raise ValueError(f"duplicate claim_id: {claim_id}")
        seen_claim_ids.add(claim_id)
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"claims[{index}].text must be non-empty text")

        review_id = raw.get("review_id")
        requested_sources = raw.get("source_ids", ())
        if isinstance(requested_sources, (str, bytes)) or not isinstance(requested_sources, Sequence):
            raise TypeError(f"claims[{index}].source_ids must be a sequence")
        if any(not isinstance(item, str) or item not in source_map for item in requested_sources):
            raise ValueError(f"claims[{index}].source_ids contains an unknown source")
        requested = tuple(dict.fromkeys(requested_sources))

        if review_id is None:
            status = "UNREVIEWED"
            outcomes: tuple[str, ...] = ()
            source_ids: tuple[str, ...] = ()
            explanation = "No exact claim-support review was linked; citation presence is not treated as support."
        elif not isinstance(review_id, str) or review_id not in review_map:
            status = "REVIEW_NOT_FOUND"
            outcomes = ()
            source_ids = ()
            explanation = "The referenced review is absent or is not marked reviewed."
        else:
            review = review_map[review_id]
            if text.strip() != review["claim"].strip():
                status = "REVIEW_TEXT_MISMATCH"
                outcomes = ()
                source_ids = ()
                explanation = "Claim text does not exactly match the narrow claim recorded in the review ledger."
            else:
                review_assessments = review["assessments"]
                reviewed_sources = {item["source_id"] for item in review_assessments}
                if not requested:
                    requested = tuple(item["source_id"] for item in review_assessments)
                if not set(requested).issubset(reviewed_sources):
                    status = "SOURCE_SCOPE_MISMATCH"
                    outcomes = ()
                    source_ids = ()
                    explanation = "One or more cited sources were not assessed in the linked claim review."
                else:
                    # Evaluate every reviewed source outcome. A caller may choose a
                    # narrower citation list, but may not hide contrary assessments.
                    outcomes = tuple(item["outcome"] for item in review_assessments)
                    source_ids = tuple(item["source_id"] for item in review_assessments)
                    if "contradicts" in outcomes:
                        status = "CONTRADICTED" if set(outcomes) == {"contradicts"} else "MIXED"
                        explanation = "At least one reviewed source contradicts the exact claim."
                    elif "does_not_support" in outcomes:
                        status = "DOES_NOT_SUPPORT" if set(outcomes) == {"does_not_support"} else "MIXED"
                        explanation = "At least one reviewed source does not support the exact claim."
                    elif set(outcomes) == {"supports"}:
                        status = "DIRECT_SUPPORT"
                        explanation = "Every reviewed source assessment directly supports this exact, narrow claim."
                    elif set(outcomes).issubset({"supports", "partial_support"}):
                        status = "PARTIAL_SUPPORT"
                        explanation = "At least one reviewed source provides only partial support; this is not direct support."
                    else:
                        status = "MIXED"
                        explanation = "Reviewed source assessments have mixed outcomes."
                    cited_source_ids.update(source_ids)

        assessments.append(ClaimEvidenceAssessment(
            claim_id=claim_id,
            text=text.strip(),
            status=status,
            review_id=review_id if isinstance(review_id, str) else None,
            source_ids=source_ids,
            outcomes=outcomes,
            explanation=explanation,
        ))

    source_references = tuple(
        {
            "source_id": source_id,
            "title": str(source_map[source_id]["title"]),
            "publisher": str(source_map[source_id]["publisher"]),
            "url": str(source_map[source_id]["url"]),
        }
        for source_id in sorted(cited_source_ids)
    )
    uncertainty_data = _clean_uncertainty(uncertainty or {})
    statuses = {item.status for item in assessments}
    if gate_status == "BLOCKED":
        overall = "BLOCKED_BY_RESEARCH_QUALITY_GATE"
    elif gate_status != "PASS":
        overall = "RESEARCH_GATE_NOT_PASSED"
    elif not assessments:
        overall = "NO_CLAIMS_SUPPLIED"
    elif statuses == {"DIRECT_SUPPORT"}:
        overall = "DIRECT_SUPPORT_REVIEWED"
    else:
        overall = "REVIEW_REQUIRED"

    limitations = [
        "A direct-support outcome applies only to the exact narrow claim and source assessments recorded in the review ledger.",
        "Registry validity and citation allowlisting do not independently verify source truth, independence, freshness, or causal relevance.",
        "Claims without an exact reviewed-claim match remain unreviewed; semantic similarity is deliberately not used.",
        "The research-quality gate and source-support status are separate dimensions; neither is a trade recommendation.",
        "Uncertainty fields are passed through as caller-supplied diagnostics and are not independently recomputed here.",
        "This bridge does not generate prose, infer missing evidence, rank assets, or grant execution authority.",
    ]
    if gate_status != "PASS":
        limitations.append("Research findings must not be presented as research-gate-passing while the supplied gate status is not PASS.")

    return EvidenceAdvisorBridgeReport(
        research_gate_status=gate_status,
        overall_evidence_status=overall,
        claim_assessments=tuple(assessments),
        source_references=source_references,
        uncertainty=uncertainty_data,
        limitations=tuple(limitations),
    )
