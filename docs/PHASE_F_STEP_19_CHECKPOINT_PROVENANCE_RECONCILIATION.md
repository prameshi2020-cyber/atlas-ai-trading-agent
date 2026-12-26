# Phase F / Step 19 — Checkpoint-to-Provenance Reconciliation

## Scope

Implemented an opt-in reconciliation coordinator for isolated SQLite connections. It is not imported by the collector or feed service, does not open database paths, and performs no network I/O.

## Protocol

1. A completed checkpoint leaf is loaded through the checkpoint integrity verifier; its raw response is re-hashed.
2. The caller must provide the original complete collector batch envelope. The coordinator deliberately does not reconstruct provenance metadata or fetch timestamps from checkpoint timestamps.
3. It verifies source ID, exact raw bytes, requested range, exchange, symbol, record count, and normalized event timestamps against the checkpoint.
4. The v2 provenance adapter persists the batch. The provenance DB is committed first.
5. The read-only provenance audit must return PASS, and the stored source batch is read back and checked against the checkpoint hash, byte length, and bytes.
6. Only then is a checkpoint-side reconciliation marker committed.

## Crash recovery

The two SQLite databases cannot participate in one atomic transaction. The protocol therefore uses provenance-first, idempotent replay:
- Crash before provenance commit: retry writes the batch.
- Crash after provenance commit but before the checkpoint marker: retry encounters the same source ID and exact metadata/raw bytes; the adapter verifies the existing batch and idempotently restores any missing links. Audit and read-back then allow the marker to be written.
- Conflicting source ID, raw bytes, range, symbol, or record evidence: fail closed; no reconciliation marker is written.
- Audit failure or provenance write failure: no reconciliation marker is written.

The new acquisition_reconciliations table is additive to checkpoint schema v1 and records only PASS-verified reconciliations. Existing checkpoint leaves remain valid and are not silently upgraded or marked reconciled.

## Important limitation

At the time Step 19 was introduced, checkpoint schema v1 stored only raw response evidence and source ID, so reconciliation required the original batch envelope from the caller. Step 20 resolves this limitation for schema v2 by durably storing provenance, request parameters, and normalized records with independent envelope integrity verification. Legacy v1 leaves remain supported but still require their original batch envelope.

## Verification

- Four new tests cover normal replay/idempotency, simulated crash after provenance commit, mismatched raw evidence, and audit failure.
- Focused suite: 26 passed (reconciliation, checkpoint, and v2 provenance adapter tests).
- All tests use disposable checkpoint/provenance databases copied from the read-only Shadow DB. No live API.
- No collector/feed wiring, scheduler changes, or production cutover.
