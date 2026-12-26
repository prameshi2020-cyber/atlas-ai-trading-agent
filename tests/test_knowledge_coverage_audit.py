from scripts.audit_knowledge_coverage import audit_coverage


def test_knowledge_coverage_audit_is_read_only_and_tracks_expanded_domains():
    report = audit_coverage()
    assert report["read_only"] is True
    assert report["entry_count"] == 31
    assert report["target_count"] == 16
    targets = {item["id"]: item for item in report["targets"]}
    assert targets["crypto_derivatives"]["status"] == "covered"
    assert targets["macro_central_banks"]["status"] == "covered"
    assert targets["fx"]["status"] == "covered"
    assert targets["equities_fundamentals"]["status"] == "covered"
    assert targets["gold_commodities"]["status"] == "covered"
    assert targets["news_event_research"]["status"] == "covered"
    assert targets["cross_asset"]["status"] == "covered"
    assert targets["fund_flows"]["status"] == "covered"


def test_knowledge_coverage_audit_reports_match_ids_and_limitations():
    report = audit_coverage()
    crypto = next(item for item in report["targets"] if item["id"] == "crypto_derivatives")
    assert "crypto_perpetual_funding" in crypto["matched_entry_ids"]
    assert report["limitations"]
    assert any("does not check" in item.lower() for item in report["limitations"])
    assert any("does not certify" in item.lower() for item in report["limitations"])
