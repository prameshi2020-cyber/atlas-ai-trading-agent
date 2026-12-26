from __future__ import annotations

import copy
import json

from app.knowledge import (
    load_knowledge,
    load_sources,
    render_research_context,
    search_knowledge,
    validate_knowledge_registry,
)


def test_registry_validation_reports_resolved_source_contract_and_stable_digest():
    entries = load_knowledge()
    sources = load_sources()
    first = validate_knowledge_registry(entries, sources)
    second = validate_knowledge_registry(entries, sources)
    assert first.valid is True
    assert first.entry_count == len(entries["entries"])
    assert first.source_count == len(sources["sources"])
    assert first.unresolved_source_ids == ()
    assert first.unreferenced_source_ids == ()
    assert first.registry_sha256 == second.registry_sha256
    assert len(first.registry_sha256) == 64


def test_registry_validation_detects_duplicate_ids_and_unresolved_references():
    entries = load_knowledge()
    sources = load_sources()
    bad_entries = copy.deepcopy(entries)
    bad_sources = copy.deepcopy(sources)
    bad_entries["entries"][1]["id"] = bad_entries["entries"][0]["id"]
    bad_entries["entries"][0]["sources"].append("missing_source")
    report = validate_knowledge_registry(bad_entries, bad_sources)
    assert report.valid is False
    assert "missing_source" in report.unresolved_source_ids
    assert any("duplicate entry IDs" in issue for issue in report.issues)


def test_registry_validation_rejects_non_https_source_and_malformed_fields():
    entries = load_knowledge()
    sources = load_sources()
    bad_sources = copy.deepcopy(sources)
    bad_sources["sources"][0]["url"] = "http://example.com/source"
    report = validate_knowledge_registry(entries, bad_sources)
    assert report.valid is False
    assert any("absolute HTTPS URL" in issue for issue in report.issues)


def test_retrieval_weights_title_and_tags_and_is_deterministic():
    first = search_knowledge("crypto perpetual funding rate")
    second = search_knowledge("crypto perpetual funding rate")
    assert first[0]["id"] == "crypto_perpetual_funding"
    assert [row["id"] for row in first] == [row["id"] for row in second]
    assert first[0]["relevance"] > 0
    assert "funding" in first[0]["matched_terms"]


def test_rendered_context_resolves_source_ids_to_human_readable_citations():
    context = render_research_context("crypto perpetual funding", max_chars=5000)
    assert len(context) <= 5000
    assert "CURATED ATLAS RESEARCH CONTEXT" in context
    assert "[binance_funding]" in context
    assert "Binance Academy" in context
    assert "https://" in context
    assert "Limitations:" in context


def test_rendered_context_stays_within_requested_character_budget():
    context = render_research_context("risk position sizing", max_chars=700)
    assert len(context) <= 700
    assert "advisory only" in context


def test_registry_validation_handles_duplicate_source_ids_and_bad_dates():
    entries = load_knowledge()
    sources = load_sources()
    bad_sources = copy.deepcopy(sources)
    bad_sources["sources"][1]["id"] = bad_sources["sources"][0]["id"]
    bad_entries = copy.deepcopy(entries)
    bad_entries["updated_at"] = "not-a-date"
    report = validate_knowledge_registry(bad_entries, bad_sources)
    assert report.valid is False
    assert any("duplicate source IDs" in issue for issue in report.issues)
    assert any("ISO date" in issue for issue in report.issues)


def test_registry_validation_rejects_malformed_source_verification_date():
    entries = load_knowledge()
    sources = copy.deepcopy(load_sources())
    sources["sources"][0]["last_verified_at"] = "yesterday"
    report = validate_knowledge_registry(entries, sources)
    assert report.valid is False
    assert any("last_verified_at must be an ISO date" in issue for issue in report.issues)


def test_registry_validation_requires_complete_source_provenance_bundle():
    entries = load_knowledge()
    sources = copy.deepcopy(load_sources())
    sources["sources"][0]["verification_scope"] = None
    report = validate_knowledge_registry(entries, sources)
    assert report.valid is False
    assert any("verification provenance must be complete" in issue for issue in report.issues)


def test_registry_validation_allows_entirely_unknown_source_provenance():
    entries = load_knowledge()
    sources = copy.deepcopy(load_sources())
    unknown = next(item for item in sources["sources"] if item.get("last_verified_at") is None)
    assert all(unknown.get(field) is None for field in (
        "last_verified_at", "verification_status", "verification_method", "verification_scope"
    ))
    assert validate_knowledge_registry(entries, sources).valid is True
