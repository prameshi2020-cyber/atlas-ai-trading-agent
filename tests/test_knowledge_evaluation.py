from app.knowledge.evaluation import run_retrieval_benchmark


def test_curated_retrieval_benchmark_meets_quality_gates():
    report = run_retrieval_benchmark()
    assert report.passed is True
    assert report.case_count == 47
    assert report.top1_accuracy == 1.0
    assert report.top1_accuracy >= 0.90
    assert report.recall_at_k >= 0.95
    assert report.mean_reciprocal_rank >= report.top1_accuracy
    assert report.failures == ()
    assert report.negative_case_count == 5
    assert report.false_positive_count == 0
    assert report.negative_accuracy == 1.0


def test_retrieval_benchmark_rejects_duplicate_case_ids():
    cases = [
        {"id": "same", "query": "funding rate", "expected_top_id": "crypto_perpetual_funding"},
        {"id": "same", "query": "market microstructure", "expected_top_id": "market_microstructure"},
    ]
    try:
        run_retrieval_benchmark(cases)
    except ValueError as exc:
        assert "duplicate benchmark case id" in str(exc)
    else:
        raise AssertionError("duplicate benchmark case IDs were accepted")


def test_retrieval_benchmark_rejects_invalid_k():
    try:
        run_retrieval_benchmark(k=True)
    except ValueError as exc:
        assert "integer from 1 to 20" in str(exc)
    else:
        raise AssertionError("boolean k was accepted")


def test_retrieval_benchmark_fails_when_negative_control_returns_results():
    report = run_retrieval_benchmark(
        [{"id": "positive", "query": "funding rate interval", "expected_top_id": "crypto_perpetual_funding"}],
        negative_cases=[
            {"id": "false_positive", "query": "crypto market overview", "expected_no_match": True}
        ],
    )
    assert report.passed is False
    assert report.negative_case_count == 1
    assert report.false_positive_count == 1
    assert report.negative_accuracy == 0.0
    assert report.failures[0]["expected"] == "no_match"


def test_retrieval_benchmark_rejects_malformed_negative_control():
    try:
        run_retrieval_benchmark(
            [{"id": "positive", "query": "funding rate interval", "expected_top_id": "crypto_perpetual_funding"}],
            negative_cases=[{"id": "negative", "query": "router configuration"}],
        )
    except ValueError as exc:
        assert "expected_no_match=true" in str(exc)
    else:
        raise AssertionError("negative control without expected_no_match=true was accepted")



def test_every_curated_knowledge_entry_has_positive_benchmark_coverage():
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    entries = json.loads((root / "knowledge" / "entries.json").read_text(encoding="utf-8"))["entries"]
    benchmark = json.loads((root / "knowledge" / "retrieval_benchmark.json").read_text(encoding="utf-8"))
    covered = {case["expected_top_id"] for case in benchmark["cases"]}

    assert {entry["id"] for entry in entries} <= covered
    assert sum(case["expected_top_id"] == "social_signal_hygiene" for case in benchmark["cases"]) >= 3
