# Phase F — Step 10: Guarded Migration Runner

Status: **implemented and validated on disposable copies only**
Date: 2026-12-24

## Implementation

- `app/market/funding_provenance_migration.py` adds a connection-only migration
  runner. It cannot open a path, create a database, or perform network I/O.
- The runner verifies the exact approved baseline columns and composite PKs,
  required compatibility view and indexes, absence of target tables,
  1,614 funding rows, three manifest rows, baseline integrity and FK checks.
- It creates four additive evidence tables and one independent schema metadata
  table. It does not use SQLite `user_version`.
- Funding and manifest rows are fingerprinted before and after DDL.
- Event and manifest source links reference the exact existing composite PKs.
- Existing rows receive no inferred source links.
- SQLite DDL is executed statement-by-statement inside an explicit
  `BEGIN IMMEDIATE` transaction. This avoids Python sqlite3
  `executescript()` implicit-commit behavior and preserves rollback.
- Exact response BLOBs are capped at 5 MiB and source-batch authenticity is
  constrained to false.

## Validation results

Migration tests clone the local Shadow DB through SQLite's backup API into
pytest temporary directories. The production DB is opened read-only as the
backup source. Migration tests run only on disposable copies and cover:
- exact baseline acceptance and additive schema creation
- row-count mismatch guard
- pre-existing migration-table guard
- backup and restore round trip
- rejection of a connection with an active transaction
- injected postcondition failure and full transactional DDL rollback

Combined focused command:
`python -m pytest tests/test_funding_provenance_migration.py tests/test_funding_provenance_store.py tests/test_funding_provenance.py tests/test_funding_history.py -q`

Result: **33 passed**.

## Safety boundary

No migration is applied to `funding_history_v2.sqlite`. No API call, ingestion,
feed-service integration, cutover, or writes to `atlas.db`,
`market_feed.sqlite`, or the legacy funding DB occur.
