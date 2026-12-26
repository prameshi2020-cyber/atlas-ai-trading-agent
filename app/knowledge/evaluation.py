from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from app.knowledge.retriever import search_knowledge

BENCHMARK_PATH = Path(__file__).resolve().parents[2] / "knowledge" / "retrieval_benchmark.json"


@dataclass(frozen=True, slots=True)
class RetrievalBenchmarkReport:
    passed: bool
    case_count: int
    top1_accuracy: float
    recall_at_k: float
    mean_reciprocal_rank: float
    k: int
    negative_case_count: int
    false_positive_count: int
    negative_accuracy: float
    failures: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "PASS" if self.passed else "FAIL",
            "passed": self.passed,
            "case_count": self.case_count,
            "top1_accuracy": round(self.top1_accuracy, 6),
            "recall_at_k": round(self.recall_at_k, 6),
            "mean_reciprocal_rank": round(self.mean_reciprocal_rank, 6),
            "k": self.k,
            "negative_case_count": self.negative_case_count,
            "false_positive_count": self.false_positive_count,
            "negative_accuracy": round(self.negative_accuracy, 6),
            "failures": list(self.failures),
            "advisory_only": True,
            "execution_authority": "none",
        }


def run_retrieval_benchmark(
    cases: list[dict[str, Any]] | None = None,
    *,
    k: int = 3,
    min_top1_accuracy: float = 0.90,
    min_recall_at_k: float = 0.95,
    min_negative_accuracy: float = 1.0,
    negative_cases: list[dict[str, Any]] | None = None,
) -> RetrievalBenchmarkReport:
    if isinstance(k, bool) or not isinstance(k, int) or k < 1 or k > 20:
        raise ValueError("k must be an integer from 1 to 20")
    for name, value in (
        ("min_top1_accuracy", min_top1_accuracy),
        ("min_recall_at_k", min_recall_at_k),
        ("min_negative_accuracy", min_negative_accuracy),
    ):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
            raise ValueError(f"{name} must be within [0, 1]")

    if cases is None:
        try:
            payload = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"retrieval benchmark cannot be loaded: {exc}") from exc
        if not isinstance(payload, dict) or payload.get("version") != 1 or not isinstance(payload.get("cases"), list):
            raise ValueError("retrieval benchmark has an invalid schema")
        cases = payload["cases"]
        if negative_cases is None:
            negative_cases = payload.get("negative_cases", [])
    if not isinstance(cases, list) or not cases:
        raise ValueError("benchmark cases must be a non-empty list")
    if negative_cases is None:
        negative_cases = []
    if not isinstance(negative_cases, list):
        raise ValueError("negative benchmark cases must be a list")

    seen_ids: set[str] = set()
    failures: list[dict[str, Any]] = []
    top1_hits = 0
    recall_hits = 0
    reciprocal_ranks: list[float] = []

    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            raise ValueError(f"benchmark case[{index}] must be an object")
        case_id = case.get("id")
        query = case.get("query")
        expected = case.get("expected_top_id")
        if not all(isinstance(value, str) and value.strip() for value in (case_id, query, expected)):
            raise ValueError(f"benchmark case[{index}] requires non-empty id, query, expected_top_id")
        if case_id in seen_ids:
            raise ValueError(f"duplicate benchmark case id: {case_id}")
        seen_ids.add(case_id)

        results = search_knowledge(
            query, limit=max(k, 1), min_matched_terms=2
        )
        ranked_ids = [item["id"] for item in results]
        if ranked_ids and ranked_ids[0] == expected:
            top1_hits += 1
        if expected in ranked_ids[:k]:
            recall_hits += 1
            reciprocal_ranks.append(1.0 / (ranked_ids.index(expected) + 1))
        else:
            reciprocal_ranks.append(0.0)
            failures.append({
                "case_id": case_id,
                "expected": expected,
                "ranked_ids": ranked_ids,
            })

    negative_hits = 0
    for index, case in enumerate(negative_cases):
        if not isinstance(case, dict):
            raise ValueError(f"negative benchmark case[{index}] must be an object")
        case_id = case.get("id")
        query = case.get("query")
        if not all(isinstance(value, str) and value.strip() for value in (case_id, query)):
            raise ValueError(f"negative benchmark case[{index}] requires non-empty id and query")
        if case.get("expected_no_match") is not True:
            raise ValueError(f"negative benchmark case[{index}] must set expected_no_match=true")
        if case_id in seen_ids:
            raise ValueError(f"duplicate benchmark case id: {case_id}")
        seen_ids.add(case_id)
        results = search_knowledge(query, limit=max(k, 1), min_matched_terms=2)
        ranked_ids = [item["id"] for item in results]
        if not ranked_ids:
            negative_hits += 1
        else:
            failures.append({
                "case_id": case_id,
                "expected": "no_match",
                "ranked_ids": ranked_ids,
            })

    total = len(cases)
    top1 = top1_hits / total
    recall = recall_hits / total
    mrr = sum(reciprocal_ranks) / total
    negative_total = len(negative_cases)
    negative_accuracy = negative_hits / negative_total if negative_total else 1.0
    return RetrievalBenchmarkReport(
        passed=(
            top1 >= float(min_top1_accuracy)
            and recall >= float(min_recall_at_k)
            and negative_accuracy >= float(min_negative_accuracy)
        ),
        case_count=total,
        top1_accuracy=top1,
        recall_at_k=recall,
        mean_reciprocal_rank=mrr,
        k=k,
        negative_case_count=negative_total,
        false_positive_count=negative_total - negative_hits,
        negative_accuracy=negative_accuracy,
        failures=tuple(failures),
    )
