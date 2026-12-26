# ATLAS Phase G ? Step 26: Claim-to-Source Review Batch 3 ? Market Data Integrity

Date: 2026-12-26
Status: Implemented; official Binance documentation reviewed and source registry refreshed.

## Objective

Review the Binance-specific operational claims inside the market-data-integrity entry and replace one obsolete developer-documentation URL with the current official Spot REST API page.

## Source maintenance

- Updated binance_api_limits to the current official Binance Spot REST API documentation URL.
- Recorded direct-page reachability metadata dated 2026-12-26.
- Existing binance_spot_streams source was directly opened and used for WebSocket lifecycle and timestamp claims.

## Review results

Four claims were reviewed:

- HTTP 429 backoff, HTTP 418 ban behavior, and Retry-After: directly supported for Binance Spot REST API.
- WebSocket ping/pong and 24-hour connection lifetime: directly supported for Binance Spot streams.
- Millisecond timestamp defaults and microsecond option: directly supported for Binance Spot streams.
- Public market-data endpoint versus user-data stream separation: partially supported for the specific documented endpoint, not as a universal cross-venue statement.

The broader ATLAS candle-validation policy (closed candles, chronology, duplicates, OHLC geometry, gaps, freshness) remains explicitly unreviewed by external sources in this batch; these are system-quality requirements and need separate source/method review rather than being inferred from API documentation.

## Current ledger snapshot

- Total claim records: 21.
- Reviewed claims: 17 across 6 of 30 entries.
- Unreviewed claims: 4.
- Source assessment outcomes: 13 supports, 4 partial_support, 0 does_not_support, 0 contradicts.
- Entry coverage: 6/30 (20%).

## Verification

Focused claim-support and knowledge registry tests: 14 passed. The full Phase G static verification, including registry validation, retrieval benchmark, source audit, claim-support ledger, compileall, and diff check, is recorded in the Step 26 completion update.

## Safety

**Advisory-only. Execution authority: none.** No collector behavior, live data acquisition, trading logic, RiskState, Broker, execution, or production database behavior changed.
