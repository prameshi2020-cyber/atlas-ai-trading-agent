from app.knowledge import load_knowledge, render_research_context, search_knowledge


def test_knowledge_registry_has_sources_and_unique_entry_ids():
    payload = load_knowledge()
    ids = [entry["id"] for entry in payload["entries"]]
    assert len(ids) == len(set(ids))
    assert len(ids) >= 8
    assert all(entry.get("sources") for entry in payload["entries"])


def test_search_knowledge_retrieves_crypto_funding_and_overfitting():
    funding = search_knowledge("crypto perpetual funding rate")
    assert funding[0]["id"] == "crypto_perpetual_funding"
    overfit = search_knowledge("backtest overfitting walk forward validation")
    assert overfit[0]["id"] == "backtest_overfitting"


def test_research_context_is_bounded_and_advisory_only():
    context = render_research_context("risk drawdown position sizing", max_chars=1200)
    assert len(context) <= 1200
    assert "advisory only" in context
    assert "Sources:" in context


def test_search_knowledge_handles_empty_query_and_rejects_bad_limit():
    assert search_knowledge("   ") == []
    try:
        search_knowledge("risk", limit=0)
    except ValueError as exc:
        assert "positive integer" in str(exc)
    else:
        raise AssertionError("invalid limit was accepted")


def test_research_retrieval_abstains_on_weak_or_unrelated_term_overlap():
    assert search_knowledge(
        "how to configure a home router wifi mesh", min_matched_terms=2
    ) == []
    assert search_knowledge("market market market", min_matched_terms=2) == []
    assert search_knowledge(
        "sourdough bread fermentation hydration starter recipe", min_matched_terms=2
    ) == []


def test_dashboard_retrieval_default_preserves_single_term_search():
    results = search_knowledge("funding")
    assert results
    assert any(item["id"] == "crypto_perpetual_funding" for item in results)


def test_retrieval_rejects_invalid_minimum_matched_terms():
    for value in (True, 0, -1, 1.5, "2"):
        try:
            search_knowledge("funding rate", min_matched_terms=value)
        except ValueError as exc:
            assert "positive integer" in str(exc)
        else:
            raise AssertionError(f"invalid min_matched_terms was accepted: {value!r}")


def test_research_context_abstains_when_query_has_only_one_corpus_term():
    context = render_research_context("market market market")
    assert context == "No matching curated knowledge. Do not infer missing evidence."


def test_cross_chain_semantics_retrieval_covers_protocol_activity_and_supply():
    protocol = search_knowledge("UTXO account model active addresses circulating supply")
    activity = search_knowledge(
        "active addresses failed transactions smart contract calls provider definitions"
    )
    supply = search_knowledge(
        "circulating supply locked tokens total supply methodology"
    )
    assert protocol[0]["id"] == "cross_chain_metric_semantics"
    assert activity[0]["id"] == "cross_chain_metric_semantics"
    assert supply[0]["id"] == "cross_chain_metric_semantics"
