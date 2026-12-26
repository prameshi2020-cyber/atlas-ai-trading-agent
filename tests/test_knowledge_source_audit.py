from datetime import date

from scripts.audit_knowledge_sources import audit_sources


def test_source_audit_distinguishes_current_and_unknown_verification():
    report = audit_sources(as_of=date(2026, 12, 26), stale_after_days=180)
    assert report["source_count"] == 61
    assert report["status_counts"]["current"] == 54
    assert report["status_counts"]["unknown"] == 7
    assert report["status_counts"]["stale"] == 0
    assert report["advisory_only"] is True
    assert report["execution_authority"] == "none"


def test_source_audit_discloses_verification_scope_and_independence_limitations():
    report = audit_sources(as_of=date(2026, 12, 26))
    current = [item for item in report["sources"] if item["status"] == "current"]
    assert current
    assert all("reachability" in item["verification_scope"].lower() for item in current)
    assert any("does not certify" in item.lower() for item in report["limitations"])
    assert any("does not establish source independence" in item.lower() for item in report["limitations"])


def test_source_audit_reports_descriptive_publisher_and_domain_concentration():
    report = audit_sources(as_of=date(2026, 12, 26))
    metrics = report["diversity_metrics"]
    assert metrics["publisher"]["category_count"] == 39
    assert metrics["domain"]["category_count"] == 36
    assert metrics["publisher"]["hhi"] == 0.040043
    assert metrics["domain"]["hhi"] == 0.041118
    assert metrics["publisher"]["top_3_share"] == 0.245902
    assert metrics["domain"]["top_3_share"] == 0.229508
    assert "not verified independent" in metrics["interpretation"]


def test_concentration_metrics_handle_empty_source_sets():
    from collections import Counter
    from scripts.audit_knowledge_sources import _concentration_metrics

    assert _concentration_metrics(Counter(), 0) == {
        "category_count": 0,
        "hhi": 0.0,
        "top_3_share": 0.0,
        "largest_share": 0.0,
    }


def test_concentration_metrics_are_deterministic_for_small_fixture():
    from collections import Counter
    from scripts.audit_knowledge_sources import _concentration_metrics

    result = _concentration_metrics(Counter({"A": 3, "B": 1}), 4)
    assert result == {
        "category_count": 2,
        "hhi": 0.625,
        "top_3_share": 1.0,
        "largest_share": 0.75,
    }



def test_source_audit_rolls_up_explicit_publisher_organization_families():
    report = audit_sources(as_of=date(2026, 12, 26))
    metrics = report["diversity_metrics"]["publisher_identity"]

    assert metrics["category_count"] == 34
    assert metrics["hhi"] == 0.050255
    assert metrics["top_3_share"] == 0.278689
    assert metrics["largest_share"] == 0.098361
    assert metrics["mapped_source_count"] == 15
    assert metrics["unmapped_source_count"] == 46
    assert metrics["mapped_publisher_label_count"] == 8
    assert metrics["unmapped_publisher_label_count"] == 31

    assert report["publisher_identity_counts"]["Binance"] == 6
    assert report["publisher_identity_counts"]["Commodity Futures Trading Commission"] == 4
    assert report["publisher_identity_counts"]["Glassnode"] == 5


def test_source_audit_keeps_raw_publisher_labels_and_unmapped_labels_distinct():
    report = audit_sources(as_of=date(2026, 12, 26))

    assert report["diversity_metrics"]["publisher"]["category_count"] == 39
    assert report["publisher_counts"]["CFTC"] == 3
    assert report["publisher_counts"]["U.S. Commodity Futures Trading Commission"] == 1

    unmapped = next(
        item for item in report["sources"]
        if item["publisher"] == "Federal Reserve Bank of St. Louis"
    )
    assert unmapped["publisher_identity"] == "Federal Reserve Bank of St. Louis"
    assert unmapped["publisher_identity_status"] == "unmapped"


def test_publisher_identity_registry_rejects_aliases_missing_from_source_registry(tmp_path, monkeypatch):
    import json
    from scripts import audit_knowledge_sources

    registry = {
        "schema_version": 1,
        "entities": [{
            "id": "bad",
            "canonical_name": "Bad Alias",
            "publisher_labels": ["Publisher That Does Not Exist"],
            "grouping_scope": "same_company",
            "rationale": "test",
            "evidence": [{
                "url": "https://example.com",
                "supports": "test evidence",
            }],
        }],
    }
    path = tmp_path / "publisher_identity_registry.json"
    path.write_text(json.dumps(registry), encoding="utf-8")
    monkeypatch.setattr(audit_knowledge_sources, "PUBLISHER_IDENTITY_PATH", path)

    import pytest
    with pytest.raises(ValueError, match="not present in sources.json"):
        audit_knowledge_sources._load_publisher_identity_registry({"Known Publisher"})
