# Phase F / Step 22 — Recovery Simulation & Failure Injection

## Scope

Added deterministic fault-injection coverage around the isolated checkpoint/provenance recovery protocol. All tests use temporary checkpoint databases and disposable provenance DB copies. No live API, collector/feed wiring, scheduler modification, or production cutover.

## Failure scenarios exercised

1. Durable checkpoint commit followed by a simulated process restart: run-level recovery loads the stored envelope and reconciles without caller-held batch data.
2. Provenance commit completed but checkpoint marker absent: retry detects the exact existing source batch, verifies it, and writes the marker without duplicating source rows.
3. Provenance write succeeds inside the adapter but an injected exception occurs before coordinator commit: outer transaction rollback removes the partial batch and no checkpoint marker is written.
4. Provenance audit forced to FAIL: the provenance evidence may remain committed for later inspection/retry, but no PASS marker is written.
5. Raw response/envelope tampering and mismatched input: integrity checks fail closed before provenance mutation.
6. Two concurrent recovery workers on separate SQLite connections: both converge to RECONCILED, while exactly one source batch and one reconciliation marker remain.
7. A caller-owned active provenance transaction: coordinator rejects the connection instead of accidentally committing unrelated caller work.
8. Pending acquisition leaves: run-level status remains PARTIAL and never claims complete reconciliation.

## Transaction-boundary hardening

Fault injection exposed that the provenance adapter uses a SAVEPOINT. When invoked without an outer transaction, releasing that SAVEPOINT can commit its work before the coordinator's explicit commit point. The coordinator now:
- rejects a provenance connection that already has an active transaction;
- starts `BEGIN IMMEDIATE` before invoking the adapter;
- lets the adapter's SAVEPOINT nest inside the coordinator-owned transaction;
- commits only after adapter success, and rolls back all adapter writes on any pre-commit exception.

This makes the coordinator's provenance commit boundary explicit and protects caller-owned transaction state.

## Verification

- Focused regression suite: 85 passed in 18.65 seconds.
- Full repository test suite: **2,166 passed in 659.38 seconds** (exit code 0).
- `compileall -q app tests`: passed.
- Shadow DB checked read-only after the run: SHA256 unchanged at `2f6db1817aeb75ec1362ad947a4929f7800b8bf31485cf61e1756b5ca26fe3c9`; integrity_check=ok; foreign-key violations=0; 1,614 funding rows; 3 manifests.
- No writes to `atlas.db`, `market_feed.sqlite`, or the real Shadow DB.
