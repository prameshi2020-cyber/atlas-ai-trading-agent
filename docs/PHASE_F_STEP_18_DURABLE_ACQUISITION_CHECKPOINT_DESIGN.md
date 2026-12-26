# Phase F / Step 18 — Durable Acquisition Checkpoint

## Objective

Provide restart-safe acquisition progress without coupling checkpoint state to the Phase F provenance database or the ATLAS production databases.

## Isolated implementation

Added `app/market/funding_acquisition_checkpoint.py`. It accepts an already-open SQLite connection and never opens a database path, performs network I/O, or reaches into any production database.

Schema v1 contains:
- `acquisition_runs`: immutable request identity (exchange, symbol, dataset, requested range, API limit, boundary-semantics declaration) and run status.
- `acquisition_leaves`: planned disjoint ranges, pending/completed status, source ID, exact raw response bytes, SHA-256, byte length, record count, and completion time.
- `acquisition_checkpoint_schema`: schema version marker.

Operations:
- Initialize the isolated schema.
- Create a run with non-overlapping ranges constrained to the requested parent range.
- Atomically persist one completed leaf's raw bytes and metadata under `BEGIN IMMEDIATE`.
- On resume, load completed leaves only after verifying raw SHA-256 and byte length.
- Return only pending ranges for reacquisition.
- Mark a run COMPLETE only when all registered leaves are complete.
- Exact repeated completion is idempotent; conflicting evidence for an already completed range is rejected.

## Recovery model

After restart, the caller opens the same isolated checkpoint database, verifies completed leaves, and reacquires only pending ranges. Completed raw responses remain available for deterministic downstream replay and provenance reconstruction.

The checkpoint store intentionally does not itself persist into `funding_rates_v2`, `funding_source_batches`, or any ATLAS market database. Cross-database atomic commit is not claimed. A later integration must explicitly define reconciliation between checkpoint evidence and provenance-store commits, including crash windows between the two commits, before enabling production use.

## Safety and unresolved issues

- This is a standalone utility and is not imported by the live collector or feed service.
- The module requires a caller-owned connection; it does not select or create a path.
- Boundary semantics are recorded as metadata. This step does not verify Gate.io's `from`/`to` inclusivity and does not authorize live adaptive pagination.
- No production schema migration or database file was touched.
- No live API request, network collection, scheduler modification, feed integration, or cutover occurred.

## Tests

Added `tests/test_funding_acquisition_checkpoint.py` covering:
1. Close/reopen recovery, completed-leaf verification, and pending-range selection.
2. Exact idempotent retry and conflict rejection.
3. Corrupted raw-response detection on resume.
4. Overlapping/out-of-scope range rejection before run creation.
5. Run remains RUNNING until every registered leaf is durable.


## Final hardening (2026-12-25)

- Range bounds and request interval values now require true positive integers; booleans and coercible floats are rejected rather than silently converted.
- Duplicate planned ranges are rejected instead of silently deduplicated.
- Checkpoint evidence is bounded to 5 MiB per leaf and 50 MiB per run. Aggregate budget is checked transactionally before a pending leaf is committed.
- Added regression tests for invalid numeric types, duplicate ranges, and per-leaf/per-run budget exhaustion.
