# ATLAS Phase H — Multi-Asset Research Intelligence and Empirical Evidence

Status: Steps 1–6 implemented; offline H1–H6 integration runner and read-only dashboard surface implemented. Focused integration validation complete; full repository regression remains a separate final check.

## Safety
All outputs are advisory-only. No live ingestion, broker, order, strategy activation, RiskState, StrategyEngine, Broker, Execution, scheduler, or production database changes. Market conventions, FX assumptions, event timestamps, availability claims, statistical assumptions, trial counts, gate status, and uncertainty metadata are caller-supplied and validated or disclosed, not independently discovered.

## Step 1 — Empirical Evidence Quality Gate
Implemented in `app.analysis.research_evidence_quality`. It validates lineage, point-in-time assertions, chronology, train/test separation, walk-forward design, holdout, costs, benchmark, multiple testing, effective sample unit, and supplied metrics. Passing metadata checks do not prove a true or causal edge.

## Step 2 — Cross-Asset Comparability
Implemented in `app.analysis.cross_asset_comparability`. AssetMarketConvention declares quote currency, canonical unit, quoted quantity, timeframe, IANA timezone, calendar, session type/hours, and active weekdays. Currency conversion requires explicit positive FX; time-varying FX must match each timestamp exactly. No forward-fill is used. Different canonical units permit percentage-return comparison, not absolute price-level comparison. Exact UTC inner joins never fabricate missing bars. Calendar/session differences require human review.

## Step 3 — Point-in-Time Event Alignment
Implemented in `app.analysis.point_in_time_event_alignment`. It separates event time, publisher release, system availability, market observation availability, and decision cutoff. Only the latest revision available to the system and published by the decision cutoff is eligible. Later revisions are excluded. All timestamps are caller-supplied; the module cannot independently prove source publication times or ingestion latency.

## Step 4 — Empirical Uncertainty & Statistical Robustness
Implemented in `app.analysis.empirical_uncertainty`. Includes IID and moving-block percentile bootstrap intervals, Holm/Bonferroni/BH-FDR p-value adjustments, approximate Deflated Sharpe, CSCV-style PBO, and Bartlett-style effective sample size. Assumptions, trial universe, candidate universe, sample unit, costs, and leakage-free chronology remain caller responsibilities. DSR does not internally correct serial dependence; ESS is approximate; PBO is not a forecast of live failure.

## Step 5 — Evidence-to-Advisor Bridge
Implemented in `app.analysis.evidence_advisor_bridge`. A claim is linked to reviewed evidence only when its review ID exists, its text exactly matches the narrow reviewed claim, and its source IDs were assessed. Citation-only claims remain unreviewed. Direct support, partial support, contradictions, non-support, mixed outcomes, missing reviews, text mismatch, and source-scope mismatch remain distinct. All reviewed source outcomes are considered so cherry-picked citations cannot hide contradictory assessments. Research gate status is independent from source support. No semantic matching or aggregate confidence score is used.

## Step 6 — Unified Research Intelligence Reporting
Implemented in `app.analysis.phase_h_unified_report`. Assembles H1–H5 into one strict JSON inspection report while preserving each original component report and status. Missing/unknown components and non-finite values are rejected. A blocked component blocks the report; otherwise the report remains REVIEW_REQUIRED. Uncertainty remains diagnostic, not a pass/fail gate. No composite score or deployment-readiness claim is produced.

## Step 7 — Offline Integration and Dashboard Surface
Implemented in `app.analysis.phase_h_integration` with CLI `scripts/run_phase_h_integration.py`. An explicit versioned JSON manifest is converted into real H1–H5 reports and assembled by H6. Missing event cutoffs and uncertainty inputs remain `NOT_RUN`; no evidence, claims, or statistics are fabricated. The runner writes an atomic JSON artifact under `reports/research` by default. The dashboard reads that artifact through `GET /api/phase-h-report` and presents independent component statuses, claim-support counts, warnings, and freshness. It never runs research during a dashboard request. See `docs/PHASE_H_INTEGRATION_RUNNER.md` for the manifest contract.

## Non-goals
No live data ingestion, broker/exchange order integration, strategy activation, parameter mutation, production database changes, or automatic investment recommendations.
