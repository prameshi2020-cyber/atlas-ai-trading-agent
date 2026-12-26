# Phase F — Step 15: Mock-Only Collector-to-Adapter Integration

Status: **implemented; isolated integration tests passing**
Date: 2026-12-24

## Integration gap discovered

The opt-in collector returned a top-level aggregate `records` list and a `source_batches` list containing provenance, request parameters, and raw bytes. It did not retain the normalized records alongside each individual raw response. That shape could not safely feed the v2 adapter for multi-window or multi-symbol collection because aggregate records cannot be unambiguously partitioned back to their exact source response.

## Correction

In `app/market/funding_history.py`, provenance-mode `source_batches` now also contains the normalized `records` belonging to that exact raw response. The change is limited to the explicit `include_provenance=True` path. Legacy collection output and legacy persistence remain unchanged.

## End-to-end mock test

Added `test_mock_collector_to_v2_adapter_end_to_end_without_live_network`:
1. Creates a disposable SQLite backup of the real Shadow DB.
2. Applies schema v1 only to that temporary copy.
3. Chooses an existing funding event within an existing BTCUSDT manifest partition.
4. Injects a fake Gate.io HTTP client and exact response bytes; no network request is possible.
5. Runs `collect_funding_history(..., include_provenance=True)`.
6. Passes the exact per-response batch directly to `persist_funding_batches_v2`.
7. Verifies the existing event is linked to its raw response and manifest.
8. Runs the read-only integrity audit and requires PASS.

Expected persistence result:
- one source batch inserted;
- zero duplicate funding observations inserted;
- one funding-event source link inserted;
- one manifest source link inserted.

## Regression

Final focused Phase F + funding-history + market-feed-service regression, including the mock-only collector-to-adapter integration: **60 passed in 18.43 seconds**. Python compileall passed.

The full repository suite result from the preceding Step 13 checkpoint remains 2,139 passed; it predates this small opt-in payload-shape change. The affected funding-history tests and all focused provenance tests were rerun afterward.

## Safety boundary

The HTTP client is replaced with a fake in the integration test. Only disposable database copies are migrated or written. No production migration, live API request, scheduled task change, legacy writer change, `atlas.db` write, `market_feed.sqlite` write, or feed-service wiring was performed.

## Next

Review provider-side time-boundary and pagination semantics, then design a separately gated feed integration. Keep live ingestion and production migration disabled.
