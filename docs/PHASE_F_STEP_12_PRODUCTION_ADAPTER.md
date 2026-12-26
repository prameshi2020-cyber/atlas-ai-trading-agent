# Phase F — Step 12: Production-Schema Persistence Adapter

Status: **implemented; isolated-copy validation complete; production activation remains NO-GO**
Date: 2026-12-24

## Purpose

Provide a persistence path that writes exact Gate.io response evidence directly into the approved Phase F schema and the existing `funding_rates_v2` table. Do not create a second normalized observation table.

## Implementation

New module: `app/market/funding_provenance_v2_store.py`

Public entry point:
`persist_funding_batches_v2(conn, batches)`

Properties:
- Caller-supplied SQLite connection only; no database path opening and no network calls.
- Requires migration schema v1 and enabled SQLite foreign keys.
- Reuses the existing provenance/raw-response validator before writes.
- Enforces 5 MiB per-response and 50 MiB aggregate-per-run limits.
- Recomputes SHA-256 from exact raw bytes before persistence.
- Stores exact raw response BLOB and verifies hash, byte length, and bytes on read-back.
- Writes into the existing `funding_rates_v2` model with `contract_type='UNKNOWN'` and `availability_basis='UNKNOWN'`; does not infer publication/availability time or contract type.
- Does not overwrite an existing event. Matching key + matching rate adds another source link; conflicting rate aborts the run.
- Supports multiple source batches per funding event.
- Links batches to matching existing manifest partitions only when the event timestamp is within the manifest's explicit `start/end` window.
- Uses one run-level savepoint; any error rolls back all batches, funding rows, and links in that run.
- Leaves existing single-source compatibility fields unchanged; the many-to-many link table is the authoritative evidence relationship.
- Includes `persist_contract_snapshot_v2` for append-only contract metadata, with UNKNOWN-only normalization, NULL validity intervals, exact raw-response hash/length validation, read-back verification, and idempotent snapshot IDs.

## Prototype isolation

`funding_provenance_store.py` remains an isolated prototype using its own `funding_observations` table. It now refuses to initialize when the production Phase F schema marker exists. The new v2 adapter is the only persistence adapter intended for the migrated schema.

## Tests

New test module: `tests/test_funding_provenance_v2_store.py`

Covers:
- linking two raw batches to one existing funding event and its manifest;
- inserting a new event while preserving UNKNOWN metadata;
- rejecting conflicting funding rates;
- rollback of an entire multi-batch run when a later batch conflicts;
- per-batch 5 MiB cap;
- aggregate 50 MiB cap before any writes;
- refusing to operate without migration schema v1;
- idempotent contract snapshot persistence with exact raw bytes;
- rejection of inferred historical validity and tampered contract response bytes;
- metadata-only contract snapshots when no raw response is available.

Focused Phase F regression result after the final adapter changes: **46 passed**.
Full repository suite after the batch adapter was added: **2,133 passed in 639.20 seconds**. The contract-snapshot extension was added afterward and covered by the final 46-test focused run.

## Safety boundary

All tests use disposable copies of the real Shadow DB created through SQLite backup. No production DB migration, network request, live ingestion, feed-service wiring, or cutover was performed.

## Remaining work

1. Review manifest matching behavior for partial windows, overlapping partitions, and malformed windows.
2. Add a dedicated source-batch integrity audit/reconciliation command.
3. Verify aggregate cap behavior under realistic response sizes and disk/WAL growth.
4. Keep feed-service wiring disabled until the adapter has a separate integration review.
5. Re-run the full repository suite after the contract-snapshot extension when practical.
6. Production migration, live API capture, and cutover remain separate NO-GO gates.
