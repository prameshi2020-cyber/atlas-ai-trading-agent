# ATLAS Phase G — Step 24: Claim-to-Source Support Review Ledger

Date: 2026-12-26
Status: Implemented; initial manual review batch recorded and schema tests passed.

## Objective

Step 23 made the citation audit limitation explicit: citation presence and allowlist membership do not prove that a source substantively supports a claim. Step 24 introduces a separate, read-only evidence-review ledger for narrow claims drawn from curated knowledge entries.

## Design

- knowledge/claim_support_reviews.json stores claim-level review records and per-source assessments.
- app/knowledge/claim_support.py validates review IDs, entry/source references, status transitions, assessment outcomes, and required rationale/limitations.
- scripts/audit_claim_support.py reports reviewed versus unreviewed claim counts and outcome counts.
- A supports result applies only to the exact narrow claim in that record and the inspected source. partial_support is not full support.
- not_reviewed is an explicit state and cannot carry an assessment.
- Schema validity is deliberately separate from evidence quality. VALID_SCHEMA must never be interpreted as all claims being supported.

## Initial manual review batch

Reviewed 7 claims across 3 of 30 knowledge entries, using the publisher pages recorded in the source registry:

- Risk-based position sizing: CME directly supports the dependency on stop location and account risk amount. The generalized division formula and extra ATLAS friction adjustments are only partially supported by the inspected CME example. The gap/illiquidity stop-loss caveat remains unreviewed.
- Perpetual funding: Binance directly supports periodic long/short cash flows and payer direction. Its contract-specific interval behavior is only partial evidence for the broader cross-venue statement.
- Social-signal hygiene: CFTC directly supports warnings against acting on social-media tips and describes coordinated pump-and-dump activity. Bot prevalence and paid-promotion classification remain explicitly unreviewed.

No unreviewed claim was silently promoted to supported. No source was marked as claim-verified in the source freshness registry.

## Verification

- Focused tests: 4 passed.
- Registry/source linkage is validated against entries.json and sources.json.
- The ledger is read-only and does not change retrieval ranking, advisor prompts, trading logic, RiskState, Broker, execution, or production databases.

## Safety

**Advisory-only. Execution authority: none.** This step adds an evidence-review process and audit CLI only.
