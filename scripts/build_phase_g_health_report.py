from __future__ import annotations

from datetime import date
from pathlib import Path
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.knowledge.advisor_evaluation import run_advisor_contract_benchmark
from app.knowledge.claim_support import validate_claim_support_reviews
from app.knowledge.evaluation import run_retrieval_benchmark
from app.knowledge.validation import validate_knowledge_registry
from scripts.audit_knowledge_sources import audit_sources


def build_phase_g_health_report(*, as_of: date | None = None) -> dict[str, Any]:
    """Build an offline, read-only snapshot of Phase G research-layer gates."""
    as_of = as_of or date.today()
    registry = validate_knowledge_registry()
    claims = validate_claim_support_reviews()
    retrieval = run_retrieval_benchmark()
    advisor = run_advisor_contract_benchmark()
    source_audit = audit_sources(as_of=as_of)

    source_counts = source_audit["status_counts"]
    claim_payload = claims.to_dict()
    retrieval_payload = retrieval.to_dict()
    advisor_payload = advisor.to_dict()

    gates = {
        "knowledge_registry": registry.valid,
        "claim_support_ledger_schema": claims.valid,
        "all_registered_claim_reviews_resolved": claims.valid and claims.unreviewed_claim_count == 0,
        "retrieval_quality": retrieval.passed,
        "advisor_contract_fixtures": advisor.passed,
        "no_stale_or_invalid_future_sources": (
            source_counts.get("stale", 0) == 0
            and source_counts.get("invalid_future_date", 0) == 0
            and source_counts.get("needs_review", 0) == 0
        ),
    }
    warnings = []
    if source_counts.get("unknown", 0):
        warnings.append(
            f"{source_counts['unknown']} source records have unknown verification dates; URL availability is not inferred."
        )
    if claims.reviewed_entry_count < claims.total_entry_count:
        warnings.append(
            f"Claim-level source review covers {claims.reviewed_entry_count}/{claims.total_entry_count} knowledge entries; "
            "registry and retrieval validity do not certify every claim in every entry."
        )
    warnings.append(
        "Advisor evaluation uses deterministic fixtures only; it does not measure live-model factual reliability."
    )

    return {
        "schema_version": 1,
        "report_type": "phase_g_offline_health",
        "as_of": as_of.isoformat(),
        "status": "PASS" if all(gates.values()) else "FAIL",
        "passed": all(gates.values()),
        "gates": gates,
        "registry": registry.to_dict(),
        "source_audit": {
            "source_count": source_audit["source_count"],
            "status_counts": source_counts,
            "publisher_identity_diversity": source_audit["diversity_metrics"]["publisher_identity"],
            "limitations": source_audit["limitations"],
        },
        "claim_support": claim_payload,
        "retrieval": retrieval_payload,
        "advisor_contract": advisor_payload,
        "warnings": warnings,
        "advisory_only": True,
        "execution_authority": "none",
        "side_effects": "read_only; no network access, database writes, provider ingestion, scheduler changes, or execution calls",
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json
    parser = argparse.ArgumentParser(description="Build offline ATLAS Phase G health report")
    parser.add_argument("--as-of", help="ISO date for deterministic source audit")
    parser.add_argument("--output", help="optional path to write the JSON report")
    args = parser.parse_args(argv)
    try:
        as_of = date.fromisoformat(args.as_of) if args.as_of else date.today()
        report = build_phase_g_health_report(as_of=as_of)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({
            "status": "FAIL",
            "passed": False,
            "error": str(exc),
            "advisory_only": True,
            "execution_authority": "none",
        }, ensure_ascii=False, indent=2))
        return 2
    rendered = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        from pathlib import Path
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(rendered, encoding="utf-8")
        print(f"Health report written: {output}")
    else:
        print(rendered, end="")
    return 0 if report["passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())

