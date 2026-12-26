# Phase F / Step 20 — Durable Batch Envelope

## Objective

Remove the dependency on process memory for replaying a completed funding acquisition leaf. Checkpoint schema v2 now stores the complete normalized/provenance envelope alongside the exact raw response.

## Schema v2

`acquisition_leaves` gains four nullable columns:
- `provenance_json`
- `request_params_json`
- `records_json`
- `envelope_sha256`

The raw response remains in its existing BLOB column with its own SHA-256 and byte-length checks. Envelope JSON uses deterministic key ordering, compact separators, UTF-8, and rejects NaN/Infinity. Its digest covers provenance, request parameters, and normalized records; the raw body is independently hashed and is not duplicated into JSON.

## Atomic checkpoint behavior

`record_completed_leaf(..., batch_envelope=...)` validates the envelope shape, exact raw-body equality, and normalized record count, then writes all evidence in the same `BEGIN IMMEDIATE` transaction as the COMPLETE state. Exact retries are idempotent. A retry that changes any envelope field is rejected.

`load_completed_leaves` independently verifies the raw body digest/length and the envelope digest/completeness. It reconstructs a ready-to-replay collector batch using the stored raw BLOB. Legacy v1 leaves without envelope metadata remain readable but require the original batch envelope to be supplied by a caller.

## Migration

Checkpoint schema version advances from v1 to v2 using additive nullable columns. Existing completed leaves and pending leaves are preserved. The migration is idempotent and only affects the caller-supplied checkpoint DB. Newly created checkpoint DBs start at v2.

## Reconciliation improvement

`reconcile_checkpoint_leaf` now accepts `batch=None` and automatically loads the durable envelope from the selected leaf. The caller no longer needs to retain or reconstruct the original batch in memory for v2 checkpoint rows. The provenance-first commit, audit PASS, read-back verification, and checkpoint reconciliation marker protocol from Step 19 remain unchanged.

## Verification

- Added tests for envelope round-trip, envelope tamper detection, exact retry/idempotency, conflicting retry rejection, and additive v1-to-v2 migration.
- Reconciliation tests now exercise replay from the checkpoint without supplying a batch argument.
- Focused regression suite: 79 passed in 16.19 seconds; compileall passed.
- All test databases are temporary copies/in-memory databases. No live API, collector/feed wiring, production DB changes, or cutover.
