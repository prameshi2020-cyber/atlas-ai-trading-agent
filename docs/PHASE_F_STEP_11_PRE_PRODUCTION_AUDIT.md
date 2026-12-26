# Phase F — Step 11: Pre-Production Audit

Status: **audit completed on disposable copies; production remains NO-GO**
Date: 2026-12-24

## Scope and safety

- The source Shadow DB was opened read-only and cloned through SQLite's backup API.
- All migration and constraint tests ran against temporary copies.
- No production migration, API request, ingestion, feed-service activation, or cutover was performed.
- The legacy funding DB, `market_feed.sqlite`, and `atlas.db` were not targeted.

## Baseline verified

- SQLite: 3.49.1
- `funding_rates_v2`: 1,614 rows
- `funding_partition_manifest`: 3 rows
- Funding primary key: `(exchange, contract_type, symbol, funding_time_utc_ms)`
- Manifest primary key: `(exchange, symbol, dataset, time_window)`
- `PRAGMA integrity_check`: `ok`
- `PRAGMA foreign_key_check`: empty

Observed current data contains three Gate.io symbols (BTCUSDT, ETHUSDT, SOLUSDT), 538 rows each. Their current `contract_type` is UNKNOWN; settlement/quote columns are NULL. No historical contract classification is inferred.

## Audit findings and repairs

### 1. Contract snapshot CHECK accepted missing hash metadata

A disposable-database test demonstrated that SQLite CHECK expressions evaluating to NULL can pass. The original constraint could therefore accept a non-NULL raw response while its SHA-256 field was NULL.

**Fixed:** the migration now explicitly requires non-NULL hash and byte length, lowercase hexadecimal SHA-256 shape, positive byte length, exact BLOB length match, and the 5 MiB cap.

### 2. Source batch hash format was under-constrained

**Fixed:** source batch SHA-256 now requires 64 lowercase hexadecimal characters. The database constraint checks format and length only; it does not calculate SHA-256. A future production persistence adapter must recompute the digest from the exact bytes before insert and verify it after read-back. Hash identity is not provider authenticity.

### 3. Prototype persistence schema is not the production schema

The isolated `funding_provenance_store.py` prototype uses a separate `funding_observations` table and a different row-link key containing `settlement_asset`. The production migration instead links directly to the existing `funding_rates_v2` primary key and intentionally does not create duplicate observations.

The prototype must not initialize on a migrated production DB. **Fixed:** `initialize_provenance_store` now detects the production migration marker and raises a clear error before creating any prototype tables.

A dedicated production-schema persistence adapter is still required. Until it exists and is tested, Phase F provenance capture is not ready to be connected to the feed service.

### 4. Referential integrity and limits

Disposable tests now verify:
- one funding event can link to multiple source batches;
- manifest-to-batch links work against the exact manifest composite key;
- linked source batches cannot be deleted (RESTRICT);
- nonexistent funding-event links are rejected;
- source batches larger than 5 MiB are rejected;
- contract snapshots cannot claim inferred historical validity;
- incomplete or malformed raw-response hash metadata is rejected.

## Test results

Focused Phase F regression command:

`python -m pytest tests/test_funding_provenance_migration.py tests/test_funding_provenance_store.py tests/test_funding_provenance.py tests/test_funding_history.py -q`

Result after audit repairs: **36 passed**.

Full repository test command:

`python -m pytest -q`

Result: **2,126 passed in 624.45 seconds; exit code 0**. The test session's production-`atlas.db` write blocker and before/after SHA-256 guard remained active.

## Remaining NO-GO items

1. Implement a production-schema adapter that writes directly to the migrated `funding_rates_v2` model and the new evidence/link tables without a duplicate observations table.
2. Ensure the adapter verifies exact raw response SHA-256 and byte length, handles duplicate/conflicting events, and atomically inserts batch + event links + manifest links.
3. Add transaction-failure tests proving no partial evidence survives.
4. Measure representative provider response sizes before approving the 5 MiB per-batch and 50 MiB per-run caps.
5. Define safe behavior for events that cannot be matched to the existing funding table's exact composite key.
6. Re-run the complete test suite and a read-only production baseline audit.
7. Obtain separate approval for the exact target and migration before any real Shadow DB write.
8. Keep live API ingestion and cutover as separate approval gates.

## Decision

**Step 11 audit: complete. Production migration: NO-GO. Live capture: NO-GO. Cutover: NO-GO.**

The next engineering task is the production-schema persistence adapter, not execution of the migration.


## Post-test source DB verification

After the focused and full-suite runs, the Shadow DB was reopened read-only:
- SHA-256 unchanged: `2f6db1817aeb75ec1362ad947a4929f7800b8bf31485cf61e1756b5ca26fe3c9`
- funding rows: 1,614
- manifest rows: 3
- tables remain exactly `funding_partition_manifest` and `funding_rates_v2`
- integrity check: `ok`
- foreign-key violations: 0

Step 11 audit is complete. Step 12 now supplies a production-schema adapter, but it is still tested only on disposable migrated copies; no real migration or live capture has been authorized.
