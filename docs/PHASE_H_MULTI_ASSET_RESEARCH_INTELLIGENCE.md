# ATLAS Phase H — Multi-Asset Research Intelligence and Empirical Evidence

Status: In progress — Steps 1, 2, and 3 implemented.

## Safety
All outputs are advisory-only. No live ingestion, broker, order, strategy activation, RiskState, StrategyEngine, Broker, Execution, scheduler, or production database changes. Market conventions, FX assumptions, event timestamps, and availability claims are caller-supplied and validated, not discovered.

## Step 1 — Empirical Evidence Quality Gate
Implemented in `app.analysis.research_evidence_quality`. It validates lineage, point-in-time assertions, chronology, train/test separation, walk-forward design, holdout, costs, benchmark, multiple testing, effective sample unit, and supplied metrics. Passing metadata checks do not prove a true or causal edge.

## Step 2 — Cross-Asset Comparability
Implemented in `app.analysis.cross_asset_comparability`. AssetMarketConvention declares quote currency, canonical unit, quoted quantity, timeframe, IANA timezone, calendar, session type/hours, and active weekdays.

`normalize_close_prices` applies close × FX rate to target currency ÷ quoted quantity. Cross-currency data requires explicit positive FX. A time-varying FX series must match every source timestamp; no forward-fill is used. Scalar FX is a constant-rate scenario only. Different canonical units permit percentage-return comparison, not absolute price-level comparison.

`validate_cross_asset_comparability` exposes separate return and price-level readiness flags. Different calendars, sessions, or weekdays require human review. Exchange holidays and daylight-saving session schedules are not embedded.

`align_normalized_prices` performs an exact UTC inner join, calculates percentage returns, enforces minimum overlap, and reports dropped observations and coarse interval gaps. It never forward-fills or fabricates bars. Exact timestamp matching does not prove simultaneous information availability.

## Step 3 — Point-in-Time Event Alignment
Implemented in `app.analysis.point_in_time_event_alignment`. It separates event occurrence/period time, publisher release time, system availability time, market observation time, market-data availability time, and decision cutoff.

For each event and decision cutoff, only the latest vintage with both publication and system availability at or before the decision is eligible. Later revisions are excluded even when they refer to an earlier event period. Naive timestamps, invalid publication/availability order, duplicate revision identities, and impossible supersession references are rejected.

All event and availability timestamps are caller-supplied. The module cannot independently prove source publication times or historical ingestion latency. A structurally valid timeline is not proof of data provenance or economic relevance.

## Planned continuation
4. Empirical uncertainty, bootstrap assumptions, multiple testing, and effective sample policy.
5. Evidence-to-advisor bridge with explicit unsupported/uncertain claims.
6. Unified Phase H reporting without opaque composite scores.

## Non-goals
No live data ingestion, broker/exchange order integration, strategy activation, parameter mutation, production database changes, or automatic investment recommendations.
