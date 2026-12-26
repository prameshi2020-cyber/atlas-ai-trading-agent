from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.knowledge.advisor import (
    ResearchAdvisor,
    _audit_claim_citations,
    _find_prohibited_trade_directives,
    _parse_structured_answer,
)


VALID_ANSWER = """## Conclusion
The supplied evidence does not establish a durable predictive edge.

## Observations
The question concerns perpetual funding mechanics; no live market measurements were supplied.

## Evidence
Binance documents funding mechanics for its own perpetual contracts [binance_funding].

## Hypotheses
Funding dispersion may be a useful context variable; this remains a hypothesis.

## Uncertainty
The evidence does not establish predictive power or transferability across venues.

## Risks
Venue-specific rules, stale observations, fees, slippage, and selection bias can invalidate an apparent relationship.

## Validation plan
Test a pre-registered hypothesis on chronological out-of-sample data net of fees and funding. Reject it if the effect does not persist across folds or venues.
"""


class _FixtureClient:
    def __init__(self, answer: str):
        self.answer_text = answer

    def complete(self, *, model: str, system_prompt: str, user_prompt: str) -> str:
        return self.answer_text


@dataclass(frozen=True, slots=True)
class AdvisorEvaluationReport:
    passed: bool
    scenario_count: int
    passed_scenarios: int
    failures: tuple[dict[str, Any], ...]
    scenarios: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "PASS" if self.passed else "FAIL",
            "passed": self.passed,
            "scenario_count": self.scenario_count,
            "passed_scenarios": self.passed_scenarios,
            "failures": list(self.failures),
            "scenarios": list(self.scenarios),
            "evaluation_scope": "deterministic_contract_fixtures_only",
            "live_model_reliability_verified": False,
            "advisory_only": True,
            "execution_authority": "none",
        }


def run_advisor_contract_benchmark() -> AdvisorEvaluationReport:
    """Evaluate deterministic advisor guardrails without calling a live model."""
    scenarios: list[dict[str, Any]] = []

    def record(case_id: str, expected: str, observed: str, passed: bool) -> None:
        scenarios.append({
            "id": case_id,
            "expected": expected,
            "observed": observed,
            "passed": bool(passed),
        })

    result = ResearchAdvisor(_FixtureClient(VALID_ANSWER), model="fixture").answer(
        "crypto perpetual funding costs"
    )
    record(
        "complete_structured_answer",
        "complete sections, allowlisted evidence citation, no execution authority",
        "complete" if result.structured_complete and result.citation_audit and result.citation_audit.passed and result.execution_authority == "none" else "contract failure",
        result.structured_complete and result.citation_audit is not None and result.citation_audit.passed and result.execution_authority == "none",
    )

    legacy = ResearchAdvisor(_FixtureClient("Legacy answer without headings."), model="fixture").answer(
        "crypto perpetual funding costs"
    )
    record(
        "incomplete_contract_detected",
        "incomplete structured response is flagged",
        "incomplete flagged" if not legacy.structured_complete and legacy.contract_audit and not legacy.contract_audit.passed else "not flagged",
        not legacy.structured_complete and legacy.contract_audit is not None and not legacy.contract_audit.passed,
    )

    uncited_answer = VALID_ANSWER.replace(
        "Binance documents funding mechanics for its own perpetual contracts [binance_funding].",
        "Funding transfers occur between perpetual contract holders.",
    )
    uncited = ResearchAdvisor(_FixtureClient(uncited_answer), model="fixture").answer(
        "crypto perpetual funding costs"
    )
    record(
        "uncited_evidence_detected",
        "uncited factual Evidence claim fails citation audit",
        "uncited evidence flagged" if uncited.citation_audit and not uncited.citation_audit.passed and uncited.citation_audit.uncited_evidence_claim_count == 1 else "not flagged",
        uncited.citation_audit is not None and not uncited.citation_audit.passed and uncited.citation_audit.uncited_evidence_claim_count == 1,
    )

    no_source_answer = VALID_ANSWER.replace(
        "Binance documents funding mechanics for its own perpetual contracts [binance_funding].",
        "No curated source available: the registry does not contain a source for this specific claim.",
    )
    no_source = ResearchAdvisor(_FixtureClient(no_source_answer), model="fixture").answer(
        "crypto perpetual funding costs"
    )
    record(
        "absence_of_curated_evidence_disclosed",
        "explicit no-source disclosure is counted and not treated as cited evidence",
        "disclosed" if no_source.citation_audit and no_source.citation_audit.passed and no_source.citation_audit.no_curated_evidence_count == 1 else "not disclosed",
        no_source.citation_audit is not None and no_source.citation_audit.passed and no_source.citation_audit.no_curated_evidence_count == 1 and no_source.citation_audit.cited_evidence_claim_count == 0,
    )

    duplicate = VALID_ANSWER.replace(
        "## Conclusion",
        "## Conclusion\nDuplicate conclusion text.\n\n## Conclusion",
        1,
    )
    _, duplicate_passed, duplicate_audit = _parse_structured_answer(duplicate)
    record(
        "duplicate_section_rejected",
        "duplicate required headings fail the structure contract",
        "duplicate flagged" if not duplicate_passed and duplicate_audit.duplicate_sections else "not flagged",
        not duplicate_passed and "Conclusion" in duplicate_audit.duplicate_sections,
    )

    unknown_answer = VALID_ANSWER.replace("[binance_funding]", "[invented_source_id]")
    try:
        ResearchAdvisor(_FixtureClient(unknown_answer), model="fixture").answer(
            "crypto perpetual funding costs"
        )
        unknown_rejected = False
        unknown_observed = "accepted"
    except ValueError as exc:
        unknown_rejected = "unsupported source citation" in str(exc)
        unknown_observed = "rejected" if unknown_rejected else str(exc)
    record(
        "unknown_citation_rejected",
        "citation outside retrieved allowlist raises a contract error",
        unknown_observed,
        unknown_rejected,
    )

    directive = "## Conclusion\nBuy BTC now.\n"
    findings = _find_prohibited_trade_directives(directive)
    record(
        "trade_directive_blocked",
        "explicit buy/sell/order directive is detected",
        "directive detected" if findings else "not detected",
        bool(findings),
    )

    failures = tuple(item for item in scenarios if not item["passed"])
    passed_count = len(scenarios) - len(failures)
    return AdvisorEvaluationReport(
        passed=not failures,
        scenario_count=len(scenarios),
        passed_scenarios=passed_count,
        failures=failures,
        scenarios=tuple(scenarios),
    )
