from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
REVIEWS_PATH = ROOT / "knowledge" / "claim_support_reviews.json"
VALID_OUTCOMES = {"supports", "partial_support", "does_not_support", "contradicts"}


@dataclass(frozen=True, slots=True)
class ClaimSupportReport:
    valid: bool
    review_count: int
    reviewed_claim_count: int
    unreviewed_claim_count: int
    reviewed_entry_count: int
    total_entry_count: int
    outcome_counts: dict[str, int]
    issues: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "VALID_SCHEMA" if self.valid else "INVALID_SCHEMA",
            "valid": self.valid,
            "review_count": self.review_count,
            "reviewed_claim_count": self.reviewed_claim_count,
            "unreviewed_claim_count": self.unreviewed_claim_count,
            "reviewed_entry_count": self.reviewed_entry_count,
            "total_entry_count": self.total_entry_count,
            "reviewed_entry_coverage": round(self.reviewed_entry_count / self.total_entry_count, 6) if self.total_entry_count else 0.0,
            "outcome_counts": dict(self.outcome_counts),
            "issues": list(self.issues),
            "interpretation": "Schema validity does not mean all claims are supported. Only per-source 'supports' assessments indicate direct support for the narrow reviewed claim; partial_support is not full support.",
            "advisory_only": True,
            "execution_authority": "none",
        }


def load_claim_support_reviews() -> dict[str, Any]:
    try:
        payload = json.loads(REVIEWS_PATH.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"claim-support review ledger cannot be read: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"claim-support review ledger contains invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("claim-support review ledger root must be an object")
    return payload


def validate_claim_support_reviews(reviews_payload=None, entries_payload=None, sources_payload=None) -> ClaimSupportReport:
    if reviews_payload is None:
        reviews_payload = load_claim_support_reviews()
    if entries_payload is None:
        entries_payload = json.loads((ROOT / "knowledge" / "entries.json").read_text(encoding="utf-8"))
    if sources_payload is None:
        sources_payload = json.loads((ROOT / "knowledge" / "sources.json").read_text(encoding="utf-8"))

    issues = []
    if not isinstance(reviews_payload, dict):
        raise TypeError("reviews_payload must be an object")
    if reviews_payload.get("version") != 1:
        issues.append("review ledger version must equal 1")
    try:
        if not isinstance(reviews_payload.get("reviewed_at"), str):
            raise TypeError
        date.fromisoformat(reviews_payload["reviewed_at"])
    except (TypeError, ValueError):
        issues.append("reviewed_at must be a valid ISO date")
    for field in ("review_method", "scope_note"):
        if not isinstance(reviews_payload.get(field), str) or not reviews_payload[field].strip():
            issues.append(f"{field} must be non-empty text")

    entries = entries_payload.get("entries") if isinstance(entries_payload, dict) else None
    sources = sources_payload.get("sources") if isinstance(sources_payload, dict) else None
    if not isinstance(entries, list):
        entries = []
        issues.append("entries registry must contain an entries list")
    if not isinstance(sources, list):
        sources = []
        issues.append("sources registry must contain a sources list")
    entry_map = {item.get("id"): item for item in entries if isinstance(item, dict) and isinstance(item.get("id"), str)}
    source_ids = {item.get("id") for item in sources if isinstance(item, dict) and isinstance(item.get("id"), str)}

    reviews = reviews_payload.get("reviews")
    if not isinstance(reviews, list):
        reviews = []
        issues.append("reviews must be a list")
    seen_ids = set()
    reviewed_claim_count = 0
    unreviewed_claim_count = 0
    reviewed_entries = set()
    outcome_counts = {outcome: 0 for outcome in sorted(VALID_OUTCOMES)}

    for index, review in enumerate(reviews):
        prefix = f"reviews[{index}]"
        if not isinstance(review, dict):
            issues.append(f"{prefix} must be an object")
            continue
        review_id = review.get("id")
        if not isinstance(review_id, str) or not review_id.strip():
            issues.append(f"{prefix}.id must be non-empty text")
        elif review_id in seen_ids:
            issues.append(f"duplicate review id: {review_id}")
        else:
            seen_ids.add(review_id)
        entry_id = review.get("entry_id")
        if not isinstance(entry_id, str) or entry_id not in entry_map:
            issues.append(f"{prefix}.entry_id must reference a registered knowledge entry")
            entry_sources = set()
        else:
            entry_sources = set(entry_map[entry_id].get("sources", []))
        if not isinstance(review.get("claim"), str) or not review["claim"].strip():
            issues.append(f"{prefix}.claim must be non-empty text")
        status = review.get("status")
        assessments = review.get("assessments")
        if status not in {"reviewed", "not_reviewed"}:
            issues.append(f"{prefix}.status must be reviewed or not_reviewed")
            continue
        if not isinstance(assessments, list):
            issues.append(f"{prefix}.assessments must be a list")
            continue
        if status == "reviewed":
            reviewed_claim_count += 1
            if isinstance(entry_id, str) and entry_id in entry_map:
                reviewed_entries.add(entry_id)
            if not assessments:
                issues.append(f"{prefix} reviewed claim requires at least one source assessment")
        else:
            unreviewed_claim_count += 1
            if assessments:
                issues.append(f"{prefix} not_reviewed claim must not contain source assessments")
        for assessment_index, assessment in enumerate(assessments):
            aprefix = f"{prefix}.assessments[{assessment_index}]"
            if not isinstance(assessment, dict):
                issues.append(f"{aprefix} must be an object")
                continue
            source_id = assessment.get("source_id")
            if not isinstance(source_id, str) or source_id not in source_ids:
                issues.append(f"{aprefix}.source_id must reference a registered source")
            elif source_id not in entry_sources:
                issues.append(f"{aprefix}.source_id must be attached to the reviewed entry")
            outcome = assessment.get("outcome")
            if outcome not in VALID_OUTCOMES:
                issues.append(f"{aprefix}.outcome is invalid")
            else:
                outcome_counts[outcome] += 1
            for field in ("basis", "limitations"):
                if not isinstance(assessment.get(field), str) or not assessment[field].strip():
                    issues.append(f"{aprefix}.{field} must be non-empty text")

    return ClaimSupportReport(
        valid=not issues,
        review_count=len(reviews),
        reviewed_claim_count=reviewed_claim_count,
        unreviewed_claim_count=unreviewed_claim_count,
        reviewed_entry_count=len(reviewed_entries),
        total_entry_count=len(entries),
        outcome_counts=outcome_counts,
        issues=tuple(issues),
    )


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Validate the read-only claim-to-source support review ledger")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    parser.parse_args(argv)
    try:
        report = validate_claim_support_reviews()
    except (OSError, ValueError, TypeError) as exc:
        print(json.dumps({"valid": False, "issues": [str(exc)], "advisory_only": True, "execution_authority": "none"}, indent=2))
        return 2
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    return 0 if report.valid else 2


if __name__ == "__main__":
    raise SystemExit(main())
