# Phase F / Step 21 — Run-Level Reconciliation Recovery

## Objective

Provide a deterministic run-level resume operation over durable checkpoint leaves. This composes the Step 19 per-leaf protocol with the Step 20 durable envelope.

## Implementation

`reconcile_checkpoint_run(checkpoint_conn, provenance_conn, run_id, reconciled_at_utc)`:
- Verifies that the checkpoint run exists and has registered leaves.
- Loads completed leaves in deterministic range order, validating raw-response and envelope hashes before acting.
- Skips leaves with an existing matching PASS marker; conflicting markers fail closed.
- Reconciles unmarked leaves from their durable envelopes without requiring caller-held batch objects.
- Commits each leaf as its own provenance-first idempotent unit. If a later leaf fails, earlier markers remain durable and the next invocation resumes at the first unmarked leaf.
- Reports newly reconciled, already reconciled, outstanding reconciliation, and still-pending acquisition counts.
- Returns `RECONCILED` only when every registered acquisition leaf is complete and every completed leaf has a verified reconciliation marker. Otherwise returns `PARTIAL`.

This is deliberately not a cross-database atomic transaction and does not hide partial progress. The two DBs remain separate, with idempotent replay providing crash recovery.

## Verification

- Added run-level replay and resume/skip tests.
- Added guard test proving that a run with pending acquisition leaves is not reported as RECONCILED.
- Focused regression suite: 82 passed in 16.71 seconds; compileall passed.
- Tests use temporary/in-memory checkpoint DBs and disposable provenance DB copies. No network, collector/feed integration, scheduler changes, or production cutover.
