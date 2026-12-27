# ATLAS Phase H / Step 6 — Unified Research Intelligence Reporting

Status: Implemented; verification pending.

## Purpose

`app.analysis.phase_h_unified_report` assembles the outputs of H1–H5 into one strict JSON inspection report. It preserves the original component reports and exposes their statuses separately.

## Included dimensions

1. Empirical evidence quality gate.
2. Cross-asset comparability and alignment.
3. Point-in-time event availability.
4. Statistical uncertainty diagnostics.
5. Exact reviewed claim-to-source support and advisor bridge.

## Reporting rules

- All five component reports are required; unknown component names are rejected.
- Non-finite or non-JSON values are rejected.
- A blocked component makes the unified report BLOCKED.
- Otherwise the report remains REVIEW_REQUIRED; this module does not certify deployment readiness.
- Uncertainty diagnostics are explicitly not a pass/fail gate.
- Claim-support status counts are descriptive and retain direct, partial, contradicted, mixed, and unreviewed categories.
- No weighted score, aggregate confidence, ranking, or hidden normalization is computed.
- The raw component reports are preserved for inspection.

## Safety

Pure in-memory aggregation. No network, file, database, scheduler, broker, strategy, RiskState, or execution access. The output is advisory-only with `execution_authority: none` and `deployment_ready: false`.
