from __future__ import annotations

import copy
import json
from pathlib import Path

from app.knowledge.claim_support import validate_claim_support_reviews


def _payloads():
    root = Path(__file__).resolve().parents[1]
    reviews = json.loads((root / "knowledge" / "claim_support_reviews.json").read_text(encoding="utf-8"))
    entries = json.loads((root / "knowledge" / "entries.json").read_text(encoding="utf-8"))
    sources = json.loads((root / "knowledge" / "sources.json").read_text(encoding="utf-8"))
    return reviews, entries, sources


def test_claim_support_ledger_is_valid_and_exposes_partial_support_limitations():
    reviews, entries, sources = _payloads()
    report = validate_claim_support_reviews(reviews, entries, sources)
    assert report.valid is True
    assert report.review_count == 37
    assert report.reviewed_claim_count == 37
    assert report.unreviewed_claim_count == 0
    assert report.reviewed_entry_count == 10
    assert report.outcome_counts["supports"] == 33
    assert report.outcome_counts["partial_support"] == 7
    assert report.to_dict()["advisory_only"] is True
    assert report.to_dict()["execution_authority"] == "none"
    assert "does not mean all claims are supported" in report.to_dict()["interpretation"]


def test_claim_support_ledger_rejects_unknown_source_and_duplicate_review_ids():
    reviews, entries, sources = _payloads()
    broken = copy.deepcopy(reviews)
    broken["reviews"][0]["assessments"][0]["source_id"] = "made_up_source"
    broken["reviews"][1]["id"] = broken["reviews"][0]["id"]
    report = validate_claim_support_reviews(broken, entries, sources)
    assert report.valid is False
    assert any("registered source" in issue for issue in report.issues)
    assert any("duplicate review id" in issue for issue in report.issues)


def test_claim_support_ledger_rejects_source_not_attached_to_entry():
    reviews, entries, sources = _payloads()
    broken = copy.deepcopy(reviews)
    broken["reviews"][0]["assessments"][0]["source_id"] = "binance_funding_faq"
    report = validate_claim_support_reviews(broken, entries, sources)
    assert report.valid is False
    assert any("attached to the reviewed entry" in issue for issue in report.issues)


def test_claim_support_ledger_does_not_allow_unreviewed_claim_to_smuggle_assessments():
    reviews, entries, sources = _payloads()
    broken = copy.deepcopy(reviews)
    target = copy.deepcopy(broken["reviews"][0])
    target["id"] = "synthetic_not_reviewed_guard_case"
    target["status"] = "not_reviewed"
    target["assessments"] = [{
        "source_id": "cftc_crypto_risk", "outcome": "supports",
        "basis": "Not actually reviewed.", "limitations": "None."
    }]
    broken["reviews"].append(target)
    report = validate_claim_support_reviews(broken, entries, sources)
    assert report.valid is False
    assert any("not_reviewed claim must not contain" in issue for issue in report.issues)
