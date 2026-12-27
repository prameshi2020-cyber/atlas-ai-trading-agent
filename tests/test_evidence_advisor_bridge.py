from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from app.analysis.evidence_advisor_bridge import build_evidence_advisor_bridge


def payloads():
    root = Path(__file__).resolve().parents[1]
    read = lambda name: json.loads((root / "knowledge" / name).read_text(encoding="utf-8"))
    return read("claim_support_reviews.json"), read("entries.json"), read("sources.json")


def first_review():
    reviews, entries, sources = payloads()
    review = next(item for item in reviews["reviews"] if item["status"] == "reviewed")
    return reviews, entries, sources, review


def test_exact_reviewed_claim_maps_to_direct_or_partial_support_without_inference():
    reviews, entries, sources, review = first_review()
    claim = {"claim_id": "c1", "text": review["claim"], "review_id": review["id"]}
    result = build_evidence_advisor_bridge(
        [claim], research_gate={"status": "PASS"},
        reviews_payload=reviews, entries_payload=entries, sources_payload=sources,
        uncertainty={"bootstrap_ci": {"lower": -0.01, "upper": 0.02}, "ess": 42},
    )
    item = result.claim_assessments[0]
    expected = "DIRECT_SUPPORT" if set(a["outcome"] for a in review["assessments"]) == {"supports"} else "PARTIAL_SUPPORT"
    assert item.status == expected
    assert result.execution_authority == "none"
    assert result.advisory_only is True
    assert result.overall_evidence_status == "REVIEW_REQUIRED" if expected != "DIRECT_SUPPORT" else result.overall_evidence_status == "DIRECT_SUPPORT_REVIEWED"
    json.dumps(result.to_dict(), allow_nan=False)


def test_claim_without_review_is_unreviewed_even_if_source_ids_are_cited():
    reviews, entries, sources = payloads()
    source_id = sources["sources"][0]["id"]
    result = build_evidence_advisor_bridge(
        [{"claim_id": "c1", "text": "A plausible but unreviewed claim.", "source_ids": [source_id]}],
        research_gate={"status": "PASS"}, reviews_payload=reviews,
        entries_payload=entries, sources_payload=sources,
    )
    assert result.claim_assessments[0].status == "UNREVIEWED"
    assert result.source_references == ()


def test_review_text_must_match_exactly():
    reviews, entries, sources, review = first_review()
    result = build_evidence_advisor_bridge(
        [{"claim_id": "c1", "text": review["claim"] + " extra claim", "review_id": review["id"]}],
        research_gate={"status": "PASS"}, reviews_payload=reviews,
        entries_payload=entries, sources_payload=sources,
    )
    assert result.claim_assessments[0].status == "REVIEW_TEXT_MISMATCH"
    assert result.claim_assessments[0].source_ids == ()


def test_only_assessed_sources_can_be_attached_to_a_reviewed_claim():
    reviews, entries, sources, review = first_review()
    other = next(s["id"] for s in sources["sources"] if s["id"] not in {a["source_id"] for a in review["assessments"]})
    result = build_evidence_advisor_bridge(
        [{"claim_id": "c1", "text": review["claim"], "review_id": review["id"], "source_ids": [other]}],
        research_gate={"status": "PASS"}, reviews_payload=reviews,
        entries_payload=entries, sources_payload=sources,
    )
    assert result.claim_assessments[0].status == "SOURCE_SCOPE_MISMATCH"


def test_research_gate_blocked_overrides_overall_readiness_not_claim_assessment():
    reviews, entries, sources, review = first_review()
    result = build_evidence_advisor_bridge(
        [{"claim_id": "c1", "text": review["claim"], "review_id": review["id"]}],
        research_gate={"status": "BLOCKED"}, reviews_payload=reviews,
        entries_payload=entries, sources_payload=sources,
    )
    assert result.overall_evidence_status == "BLOCKED_BY_RESEARCH_QUALITY_GATE"
    assert result.claim_assessments[0].status in {"DIRECT_SUPPORT", "PARTIAL_SUPPORT"}


@pytest.mark.parametrize("status", ["REVIEW_REQUIRED", "NOT_RUN"])
def test_nonpassing_research_gate_never_reports_research_ready(status):
    reviews, entries, sources, review = first_review()
    result = build_evidence_advisor_bridge(
        [{"claim_id": "c1", "text": review["claim"], "review_id": review["id"]}],
        research_gate={"status": status}, reviews_payload=reviews,
        entries_payload=entries, sources_payload=sources,
    )
    assert result.overall_evidence_status == "RESEARCH_GATE_NOT_PASSED"


def test_contradiction_is_explicit_and_never_averaged_away():
    reviews, entries, sources, review = first_review()
    modified = copy.deepcopy(reviews)
    target = next(item for item in modified["reviews"] if item["id"] == review["id"])
    target["assessments"][0]["outcome"] = "contradicts"
    result = build_evidence_advisor_bridge(
        [{"claim_id": "c1", "text": review["claim"], "review_id": review["id"]}],
        research_gate={"status": "PASS"}, reviews_payload=modified,
        entries_payload=entries, sources_payload=sources,
    )
    assert result.claim_assessments[0].status in {"CONTRADICTED", "MIXED"}


def test_invalid_ledger_fails_closed():
    reviews, entries, sources = payloads()
    broken = copy.deepcopy(reviews)
    broken["reviews"][0]["assessments"][0]["source_id"] = "not_registered"
    with pytest.raises(ValueError, match="claim-support ledger is invalid"):
        build_evidence_advisor_bridge(
            [], research_gate={"status": "PASS"}, reviews_payload=broken,
            entries_payload=entries, sources_payload=sources,
        )


@pytest.mark.parametrize("claims", ["bad", [None], [{"claim_id": "x", "text": ""}]])
def test_invalid_claim_inputs_are_rejected(claims):
    reviews, entries, sources = payloads()
    with pytest.raises((TypeError, ValueError)):
        build_evidence_advisor_bridge(
            claims, research_gate={"status": "PASS"}, reviews_payload=reviews,
            entries_payload=entries, sources_payload=sources,
        )


def test_duplicate_claim_ids_and_unknown_sources_are_rejected():
    reviews, entries, sources = payloads()
    with pytest.raises(ValueError, match="duplicate claim_id"):
        build_evidence_advisor_bridge(
            [{"claim_id": "x", "text": "a"}, {"claim_id": "x", "text": "b"}],
            research_gate={"status": "PASS"}, reviews_payload=reviews,
            entries_payload=entries, sources_payload=sources,
        )
    with pytest.raises(ValueError, match="unknown source"):
        build_evidence_advisor_bridge(
            [{"claim_id": "x", "text": "a", "source_ids": ["unknown"]}],
            research_gate={"status": "PASS"}, reviews_payload=reviews,
            entries_payload=entries, sources_payload=sources,
        )


def test_uncertainty_metadata_rejects_nonfinite_and_non_json_values():
    reviews, entries, sources = payloads()
    with pytest.raises(ValueError, match="finite"):
        build_evidence_advisor_bridge(
            [], research_gate={"status": "PASS"}, reviews_payload=reviews,
            entries_payload=entries, sources_payload=sources, uncertainty={"p": float("nan")},
        )
    with pytest.raises(TypeError, match="JSON-compatible"):
        build_evidence_advisor_bridge(
            [], research_gate={"status": "PASS"}, reviews_payload=reviews,
            entries_payload=entries, sources_payload=sources, uncertainty={"bad": object()},
        )


def test_unknown_gate_status_and_invalid_uncertainty_depth_fail_closed():
    reviews, entries, sources = payloads()
    with pytest.raises(ValueError, match="research_gate.status"):
        build_evidence_advisor_bridge(
            [], research_gate={"status": "READY"}, reviews_payload=reviews,
            entries_payload=entries, sources_payload=sources,
        )
    nested = {}
    cursor = nested
    for _ in range(10):
        cursor["x"] = {}
        cursor = cursor["x"]
    with pytest.raises(ValueError, match="nesting depth"):
        build_evidence_advisor_bridge(
            [], research_gate={"status": "PASS"}, reviews_payload=reviews,
            entries_payload=entries, sources_payload=sources, uncertainty=nested,
        )


def test_bridge_does_not_import_execution_or_network_modules():
    import ast
    path = Path(__file__).resolve().parents[1] / "app" / "analysis" / "evidence_advisor_bridge.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    forbidden = ("app.trading", "app.risk", "app.strategy", "requests", "httpx", "aiohttp", "ccxt", "socket", "urllib.request")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [item.name for item in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module]
        else:
            continue
        assert not any(name == prefix or name.startswith(prefix + ".") for name in names for prefix in forbidden)



def test_narrow_citation_selection_cannot_hide_a_contradictory_reviewed_source():
    reviews, entries, sources = payloads()
    review = next(
        item for item in reviews["reviews"]
        if item["status"] == "reviewed" and len(item["assessments"]) >= 2
    )
    modified = copy.deepcopy(reviews)
    target = next(item for item in modified["reviews"] if item["id"] == review["id"])
    target["assessments"][0]["outcome"] = "contradicts"
    remaining = target["assessments"][1:]
    selected_supporting = next(
        (item["source_id"] for item in remaining if item["outcome"] == "supports"),
        remaining[0]["source_id"],
    )
    result = build_evidence_advisor_bridge(
        [{
            "claim_id": "c1", "text": review["claim"], "review_id": review["id"],
            "source_ids": [selected_supporting],
        }],
        research_gate={"status": "PASS"}, reviews_payload=modified,
        entries_payload=entries, sources_payload=sources,
    )
    assessment = result.claim_assessments[0]
    assert assessment.status in {"CONTRADICTED", "MIXED"}
    assert "contradicts" in assessment.outcomes
    assert len(assessment.source_ids) == len(target["assessments"])
