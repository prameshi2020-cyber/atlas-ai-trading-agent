# Phase F — Step 8: Isolated Provenance Persistence Prototype

Status: **implemented and tested on temporary SQLite databases only**
Date: 2026-12-24

## Scope and safety boundary

This step adds an opt-in persistence layer that accepts an already-open
`sqlite3.Connection`. It never opens a database path, performs network I/O,
chooses a database, or integrates with the live feed service.

All tests use pytest temporary directories. No migration was run against
`funding_history_v2.sqlite`, the legacy funding database, `market_feed.sqlite`,
or `atlas.db`.

## New module

`app/market/funding_provenance_store.py`

- Creates four additive tables on the caller-provided connection:
  - `funding_source_batches`: exact response BLOB, SHA-256, byte length,
    endpoint, symbol, settlement, request range, and fetch timestamp.
  - `funding_observations`: normalized funding event observations.
  - `funding_row_source_links`: many-to-many links from events to retrieval
    batches, so repeated observations retain all source evidence.
  - `funding_contract_snapshots`: raw provider type and metadata, with
    normalized type fixed at UNKNOWN and historical validity unverified.
- Uses a savepoint for atomic batch persistence.
- Verifies provenance metadata against the exact raw response bytes.
- Verifies normalized rows are present in the raw JSON response.
- Enforces foreign keys and prevents conflicting rates for an existing event key.
- Repeated identical batches are idempotent. A repeated event in a later
  retrieval creates a second source link without duplicating the event.
- Contract snapshot persistence rejects inferred effective dates or normalized
  contract types.

## Deliberate limitations

- The module is not called by `collect_funding_history` or the feed service.
- There is no filesystem path API, automatic migration, scheduler, or API call.
- Contract snapshots are accepted by the storage helper but no contract metadata
  fetcher is enabled.
- The prototype schema is versioned independently; it is not yet a migration
  script for the production Shadow DB.
- Raw-byte hashes prove byte integrity, not provider authenticity.
- No provenance is retroactively attached to legacy rows.

## Tests

Run:
`python -m pytest tests/test_funding_provenance_store.py tests/test_funding_provenance.py tests/test_funding_history.py -q`

The tests cover schema creation, FK enforcement, exact BLOB retention, idempotency,
multiple source links for one event, tamper rejection, conflict rollback, and
conservative contract metadata.

## Next gate

Review the prototype and its retention/size policy before preparing a separate
production migration proposal. Production migration, real Shadow DB writes,
live API ingestion, and cutover remain disabled and require separate approval.
