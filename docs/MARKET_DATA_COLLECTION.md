# Market Data Collection Monitoring

## Purpose

The market collector now returns a structured, in-memory report for every
polling cycle. The report is diagnostic: it does not change strategy signals,
risk limits, order routing, or execution policy.

## Collection contract

`MarketCollector.collect_once()` returns a `MarketCollectionReport` with:

- UTC start and completion timestamps, duration, and configured timeframe.
- Independent ticker and candle feed reports.
- Requested, received, and successfully persisted symbol lists.
- Missing, unexpected, and duplicate symbols.
- Per-symbol fetch and persistence errors.
- A provider-level error when the complete feed request fails.

`HEALTHY` means every configured symbol was returned exactly once and
persisted for both feeds. `PARTIAL` means some usable data was collected,
but at least one symbol/feed has a gap or error. `FAILED` means neither
feed persisted any requested symbol.

For providers implementing the detailed-fetch contract, the report preserves
the exception type and a bounded error message for each failed symbol. Legacy
providers remain supported; if they return a partial batch without explaining
why, the report labels the missing symbol as "provider returned no record"
instead of inventing a network error.

Credential-like query values are redacted before error messages are exposed
in reports or logs.

## Operator visibility

`TradingOrchestrator` retains the most recent collection report and passes
it to `build_operator_health_report()`. The resulting report exposes the
structured data under `market_data` in JSON and includes feed status,
saved/requested counts, missing symbols, and representative errors in its
human-readable summary.

An incomplete collection makes the operator health report unhealthy. This is
a monitoring signal, not a new trading permission or a global trading halt.
The existing market-trading service continues to enforce its own closed-candle
and maximum-age checks before strategy evaluation. A stale or incomplete
candle set is therefore still rejected at that boundary.

## Boundaries

- No database schema changes are required.
- The collection report is in-memory and describes the latest cycle only.
- It does not claim that a provider is globally reachable based only on one
  symbol's response.
- It does not retry failed requests automatically.
- It does not alter strategy parameters, risk configuration, paper positions,
  or trading execution behavior.
