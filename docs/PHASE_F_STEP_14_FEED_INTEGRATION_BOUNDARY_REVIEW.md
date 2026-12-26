# Phase F — Step 14: Feed Integration Boundary Review

Status: **review complete; no integration changes made**
Date: 2026-12-24

## Executive finding

The Phase F v2 persistence adapter is not currently connected to the running MarketFeedService. The current service continues to use the legacy funding-history path. This separation is correct for now: the new adapter must not be activated by accident through the existing feed schedule.

## Current call path

`MarketFeedService.collect_derivatives_intelligence()`:
1. Calls derivatives and cross-exchange collectors.
2. Imports `collect_funding_history` and `write_funding_history`.
3. Calls `collect_funding_history(from_timestamp=funding_start)` without `include_provenance=True`.
4. Persists normalized records through the legacy `write_funding_history` function.

Legacy persistence:
- Default file: `data/derivatives/funding_history.sqlite`
- Table: `funding_rates`
- Key: `(symbol, timestamp)`
- Retention: latest 5,000 rows per symbol.

Phase F Shadow DB:
- File: `data/derivatives/funding_history_v2.sqlite`
- Existing canonical table: `funding_rates_v2`
- Manifest table: `funding_partition_manifest`
- Current audited contents: 1,614 funding rows and 3 manifests.
- The Phase F migration marker and provenance tables are not present in the real Shadow DB.

The v2 adapter requires a caller-supplied SQLite connection with schema v1. It is not called by the legacy writer and it does not open a DB path itself.

## Provider boundary

- `GateIoProvider` is the spot market-data provider for tickers/candles.
- Perpetual funding history is fetched separately in `funding_history.py` through the Gate.io public futures funding endpoint.
- Provenance capture is explicitly opt-in via `include_provenance=True`; it retains exact response bytes in memory only.
- The current feed caller does not opt in, so raw response bytes are not retained in the normal scheduled collection path.

## Timestamp and range semantics found in code

- Provider funding timestamps are normalized as Unix seconds.
- V2 funding event keys store milliseconds (`timestamp * 1000`); the existing Shadow data uses that convention.
- Backfill windows are contiguous and bounded to 90 days; each interval is represented as inclusive `start/end` Unix seconds.
- Records are deduplicated by timestamp within a symbol after all windows are collected.
- The feed derives the requested backfill start from the oldest stored 1h candle in `market_feed.sqlite`, capped to 179 days of lookback.
- The legacy writer and v2 adapter target different schemas and files; there is no shared transaction between them.

These are code-observed semantics. Provider-side inclusivity, pagination behavior at exact boundaries, and maximum historical lookback still require an external contract review before production ingestion.

## Integration hazards / required controls

1. Do not silently switch the scheduled feed to `include_provenance=True`; raw payload memory use and batch sizing need an explicit bounded capture plan.
2. Do not point the adapter at `atlas.db` or `market_feed.sqlite`.
3. Do not create the schema marker in the real Shadow DB until the separate migration approval gate is passed.
4. Do not mix the legacy `funding_rates` table with the v2 `funding_rates_v2` schema.
5. Keep live provider calls, schema migration, feed wiring, and cutover as distinct switches.
6. Ensure a failed provenance write cannot be reported as a successful durable capture.
7. Preserve the legacy path as a fallback until the new path has passed isolated integration and recovery drills.

## Follow-up

The mock-only collector-to-adapter harness was implemented in Step 15. It exposed and fixed one payload-shape gap: normalized records are now retained per raw response in provenance mode, so multi-window source evidence remains unambiguous.

No live API, real migration, scheduled-task change, or feed-service wiring was included. The remaining work is provider-contract verification and a separately gated feed integration review.
