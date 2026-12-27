# ATLAS Phase H — Multi-Asset Research Intelligence and Empirical Evidence

Status: H1–H6 and offline integration implemented. A local OHLCV manifest has been generated and consumed end-to-end; the live report is intentionally BLOCKED by missing point-in-time provenance and uncompleted walk-forward/untouched-holdout requirements. Full repository regression remains pending.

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

Implemented in app.analysis.phase_h_integration with CLI scripts/run_phase_h_integration.py; app.analysis.phase_h_manifest_builder builds a versioned manifest from archived local OHLCV CSVs without database or network access. The first real-data run aligned BTC, ETH, SOL, and PAXG across 8,760 exact hourly timestamps. H1 remains BLOCKED because point-in-time vintages, multi-fold walk-forward validation, and an untouched holdout are not established. H2 remains REVIEW_REQUIRED because instruments have different canonical units; H3 is NOT_RUN without an event-vintage ledger; H4 exposes descriptive asset-return bootstrap/ESS diagnostics only; H5 remains blocked by H1. The dashboard loads the fresh report at startup and displays its true BLOCKED state. See docs/PHASE_H_INTEGRATION_RUNNER.md for details.

## Non-goals
No live data ingestion, broker/exchange order integration, strategy activation, parameter mutation, production database changes, or automatic investment recommendations.
