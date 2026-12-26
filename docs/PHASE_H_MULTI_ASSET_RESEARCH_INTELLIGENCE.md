# ATLAS Phase H ? Multi-Asset Research Intelligence and Empirical Evidence

Status: In progress ? Steps 1 and 2 implemented.

## Safety
All outputs are advisory-only. No live ingestion, broker, order, strategy activation, RiskState, StrategyEngine, Broker, Execution, scheduler, or production database changes. Market conventions and FX assumptions are caller-supplied and validated, not discovered.

## Step 1 ? Empirical Evidence Quality Gate
Implemented in app.analysis.research_evidence_quality. It validates lineage, point-in-time assertions, chronology, train/test separation, walk-forward design, holdout, costs, benchmark, multiple testing, effective sample unit, and supplied metrics. Passing metadata checks do not prove a true or causal edge.

## Step 2 ? Cross-Asset Comparability
Implemented in app.analysis.cross_asset_comparability. AssetMarketConvention declares quote currency, canonical unit, quoted quantity, timeframe, IANA timezone, calendar, session type/hours, and active weekdays.

normalize_close_prices applies close ? FX rate to target currency ? quoted quantity. Cross-currency data requires explicit positive FX. A time-varying FX series must match every source timestamp; no forward-fill is used. Scalar FX is a constant-rate scenario only. Different canonical units permit percentage-return comparison, not absolute price-level comparison.

validate_cross_asset_comparability exposes separate return and price-level readiness flags. Different calendars, sessions, or weekdays require human review. Exchange holidays and daylight-saving session schedules are not embedded.

align_normalized_prices performs an exact UTC inner join, calculates percentage returns, enforces minimum overlap, and reports dropped observations and coarse interval gaps. It never forward-fills or fabricates bars. Exact timestamp matching does not prove simultaneous information availability; Step 3 addresses point-in-time event and market cutoffs.

## Planned continuation
3. Point-in-time event alignment and revision/vintage semantics.
4. Empirical uncertainty, bootstrap assumptions, multiple testing, and effective sample policy.
5. Evidence-to-advisor bridge with explicit unsupported/uncertain claims.
6. Unified Phase H reporting without opaque composite scores.

## Non-goals
No live data ingestion, broker/exchange order integration, strategy activation, parameter mutation, production database changes, or automatic investment recommendations.
