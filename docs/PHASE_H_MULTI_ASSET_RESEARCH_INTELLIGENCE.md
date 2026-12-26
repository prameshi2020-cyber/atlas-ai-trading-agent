# ATLAS Phase H — Multi-Asset Research Intelligence and Empirical Evidence

Date opened: 2026-12-26

Status: **In progress — Step 1 implemented and verified; 20 focused tests passed.**

## Mission

Raise the quality of ATLAS research outputs by making evidence provenance, point-in-time validity, study design, out-of-sample evaluation, transaction costs, benchmark comparisons, and uncertainty explicit and machine-checkable.

Phase H builds on existing research capabilities rather than duplicating them. Existing modules already provide multi-asset history loading, regime and correlation analysis, multi-asset tournaments, walk-forward evaluation, Monte Carlo stress, parameter sensitivity, and unified research briefings.

## Architecture and safety boundaries

- Research evidence contracts are pure validation code; they do not load files, query databases, call networks, or mutate state.
- Research outputs remain advisory and informational. A ready evidence packet means only that it is ready for human review.
- No output from this phase is a deployment approval, trade recommendation, or execution instruction.
- No imports from Broker, Execution, RiskState, StrategyEngine, or live market collectors.
- No production database, market-feed database, scheduler, model credentials, or external provider is changed.
- Empirical results must be net of explicitly described costs and compared against a named benchmark.
- Point-in-time availability and revision policy must be explicit; a timestamp alone is not proof of historical availability.
- Statistical significance, sample size, and confidence intervals are not treated as proof of causality or future performance.

## Existing capabilities reused

- app.analysis.history_loader and multi_asset_history: validated local multi-asset OHLCV history.
- app.analysis.research: deterministic candidate backtests and walk-forward evaluation.
- app.analysis.multi_asset_tournament: per-asset candidate tournament.
- app.analysis.portfolio_correlation: aligned cross-asset and stress correlation.
- app.analysis.parameter_sensitivity: neighborhood robustness.
- app.analysis.research_briefing and research_pipeline: unified offline advisory orchestration.
- app.analysis.research_scorecard: cohort, friction, bootstrap, and readiness analysis.
- app.knowledge: curated evidence, retrieval, citation auditing, claim-support review, and source provenance.

Phase H should connect these existing components through explicit evidence contracts and report semantics. It must not replace their specialist logic.

## Step 1 — Empirical Research Evidence Quality Gate

Implemented in app.analysis.research_evidence_quality.

The immutable packet has three parts:

1. Dataset lineage: symbol, asset class, timeframe, source, SHA-256 fingerprint, row count, time range, retrieval time, point-in-time method, revision policy, source verification status, duplicates, ordering, gaps, and missing ratio.
2. Study design: falsifiable hypothesis, named benchmark, chronological train/test intervals, walk-forward window count, untouched final holdout, transaction-cost model, number of candidates, multiple-testing method, preregistration, and falsification controls.
3. Empirical outcome: independent sample count and unit, net out-of-sample return, benchmark return, maximum drawdown, and optional Sharpe, confidence interval, and p-values.

### Readiness statuses

| Status | Meaning |
| --- | --- |
| BLOCKED | One or more hard protocol/data/metric checks failed. |
| INSUFFICIENT_EVIDENCE | Hard checks passed, but the effective sample is below the configured minimum. |
| REVIEW_REQUIRED | Hard checks passed, but warnings remain (for example unknown source verification, no preregistration, or incomplete falsification controls). |
| READY_FOR_HUMAN_REVIEW | Declared checks passed with no warnings; this is not strategy approval or evidence that the hypothesis is true. |

The passed field means only that no hard failures were found. ready_for_human_review is true only for the final status. No composite score is produced, to avoid disguising materially different evidence weaknesses inside one number.

### Important interpretation limits

- source_verification=verified refers to source identity/reachability metadata supplied by the caller; it does not certify every claim or establish source independence.
- point_in_time_verified is an explicit caller assertion backed by a named method. The validator checks that the method is documented, not that it is independently true.
- sample_size must count the declared evaluation unit (trades, independent_returns, events, or observations). Raw bar count must not be substituted for an effective independent sample without justification.
- Confidence intervals and p-values are optional inputs but their absence is disclosed as an uncertainty warning.
- A multiple-testing method is required when more than one candidate was tested; an adjusted p-value is separately disclosed when a raw p-value is supplied.
- The validator does not calculate returns, p-values, confidence intervals, Sharpe ratios, or statistical power. It validates metadata and supplied values only.

### Acceptance criteria

- Fail closed on non-chronological splits, missing point-in-time method, invalid dataset fingerprints, duplicate/out-of-order bars, excessive missing data, missing cost model, missing benchmark, invalid metrics, and uncorrected multi-candidate study design.
- Distinguish blocked studies from insufficient sample size and studies requiring human review.
- Emit strict-JSON-compatible reports with explicit advisory-only and no-execution-authority fields.
- Keep imports free of network, broker, risk, strategy, and execution packages.
- Focused tests cover positive, negative, and malformed-input cases.

## Planned continuation

1. Cross-asset comparability: explicit currency, unit, calendar, timezone, session, and return-normalization contracts before cross-asset ranking.
2. Point-in-time event alignment: event publication/availability timestamps, market observation cutoffs, and revision/vintage semantics.
3. Empirical uncertainty: confidence intervals, block/bootstrap assumptions, multiple-testing correction, and minimum effective sample policy in report contracts.
4. Evidence-to-advisor bridge: ensure narrative research claims reference empirical packets and preserve unsupported/uncertain status.
5. Unified Phase H reporting: aggregate evidence quality with existing tournament, correlation, sensitivity, and source audits without collapsing them into an opaque score.

## Non-goals

- No live data ingestion or automatic crawling.
- No broker or exchange order integration.
- No strategy activation or parameter mutation.
- No RiskState, StrategyEngine, Broker, Execution, or production database changes.
- No automatic investment recommendations.
