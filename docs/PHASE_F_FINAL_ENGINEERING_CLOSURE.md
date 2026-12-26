# Phase F — Funding Provenance: Final Engineering Closure

Date: 2026-12-25
Status: **Engineering scope complete through the pre-production acceptance gate. Production activation remains NO-GO.**

## Executive decision

Phase F's provenance, migration, persistence, checkpoint, reconciliation, recovery, and observability engineering artifacts are complete and validated on disposable databases. The implementation is deliberately not connected to the live market feed and has not migrated the real Shadow database.

This is a completed pre-production engineering phase, not authorization to begin live capture or to alter production storage.

## Delivered capabilities

1. **Canonical provenance contract** — stable canonical JSON hashing, exact raw-response byte capture, explicit source identity, and conservative authenticity semantics.
2. **Versioned production schema** — additive evidence tables and exact foreign-key relationships to the existing funding and manifest composite keys.
3. **Guarded migration runner** — connection-only; validates the exact baseline, fingerprints existing rows, performs transactional DDL, and has backup/restore and rollback tests on disposable copies.
4. **Production-schema persistence adapter** — persists exact raw response BLOBs, verifies SHA-256/length/byte read-back, links multiple sources to funding events and manifests, rejects conflicting rates, and rolls back a whole run on failure.
5. **Source integrity audit** — validates batch, event, manifest, contract snapshot, and foreign-key consistency using read-only inspection.
6. **Gate.io acquisition hardening** — validates request limits and timestamps, rejects potentially saturated responses, and retains exact response bytes. Adaptive pagination remains opt-in and requires explicit inclusive-boundary acknowledgement because provider documentation does not settle that semantic.
7. **Durable acquisition checkpoint v2** — stores exact raw evidence and a canonical batch envelope, supports exact idempotent retry, validates integer-only ranges, rejects duplicate/overlapping ranges, and enforces 5 MiB per-leaf / 50 MiB per-run staging budgets.
8. **Crash-safe reconciliation** — supports per-leaf and run-level replay, provenance-first retry, explicit transaction boundaries, marker verification, and concurrent recovery convergence.
9. **Recovery observability** — read-only report API and CLI show leaf integrity, envelope integrity, missing/pending coverage, overlap, stale/conflicting markers, provenance read-back parity, and optional cadence gaps when the caller supplies an independently verified interval.

## Key modules

- `app/market/funding_provenance.py`
- `app/market/funding_provenance_migration.py`
- `app/market/funding_provenance_v2_store.py`
- `app/market/funding_provenance_audit.py`
- `app/market/funding_history.py`
- `app/market/funding_acquisition_checkpoint.py`
- `app/market/funding_checkpoint_reconciliation.py`
- `app/market/funding_acquisition_observability.py`
- `app/market/funding_acquisition_observability_cli.py`

## Verification matrix

| Gate | Result | Evidence boundary |
|---|---|---|
| Migration baseline and constraints | PASS | Disposable copies only |
| Production-schema adapter | PASS | Disposable migrated copies only |
| Raw byte/hash/read-back integrity | PASS | Isolated test databases |
| Checkpoint idempotency and bounds | PASS | Temporary databases |
| Crash/retry/rollback/concurrency | PASS | Fault-injection tests |
| Read-only observability | PASS | Temporary databases and read-only CLI |
| Full repository regression | See final verification below | Local test suite |
| Real Shadow DB mutation | NOT PERFORMED | Intentionally prohibited |
| Live API capture / feed activation | NOT PERFORMED | Separate approval required |
| Dashboard wiring | DEFERRED | No operational checkpoint DB lifecycle or feed integration has been approved |

## Explicit production NO-GO gates

The following are intentionally not treated as completed or authorized:

- Applying migration to `data/derivatives/funding_history_v2.sqlite`.
- Enabling provenance capture in `MarketFeedService` or the scheduled feed.
- Starting live API acquisition, adaptive pagination, or automatic checkpoint/reconciliation workers.
- Dashboard wiring to a persistent checkpoint DB before its lifecycle, location, retention, and operator ownership are approved.
- Any changes to `atlas.db`, `market_feed.sqlite`, RiskState, StrategyEngine, Broker, order routing, or execution.

Before production activation, obtain separate approval for the exact target and write operation; verify a quiescent writer state; create and restore-test a SQLite-consistent backup; measure real provider response sizes against the proposed caps; review provider boundary semantics; and run the migration and post-migration audit against a disposable copy of the exact current baseline. Live capture and feed cutover remain separate gates after migration approval.

## Operational use of the observability CLI

The CLI requires explicit database paths and a run ID. It does not create missing files or initialize schemas.

```powershell
Set-Location E:\ATLAS
& .\.venv\Scripts\python.exe -m app.market.funding_acquisition_observability_cli `
  --checkpoint-db E:\path\to\checkpoint.sqlite `
  --run-id YOUR_RUN_ID `
  --provenance-db E:\path\to\funding_history_v2.sqlite
```

Only pass `--expected-interval-seconds` when the funding cadence is independently verified for the relevant contract and historical period.

## Final verification

The final full-suite, compile, diff, and production Shadow DB read-only verification results are recorded after the final code changes. See this section's final entries in the completion report.


### Final results (2026-12-25)

- Focused Phase F regression suite: **93 passed** before the final staging-budget assertion was added; the final full-suite run below includes all subsequent Phase F changes and tests.
- Full repository suite: **2,183 passed in 664.13 seconds** (exit code 0).
- `python -m compileall -q app tests`: passed.
- `git diff --check`: passed. Git emitted only line-ending normalization warnings for existing modified working-copy files; no whitespace errors.
- Production Shadow DB opened read-only after the full suite:
  - SHA-256 before/after: `2f6db1817aeb75ec1362ad947a4929f7800b8bf31485cf61e1756b5ca26fe3c9` (unchanged).
  - `PRAGMA integrity_check`: `ok`.
  - `PRAGMA foreign_key_check`: 0 violations.
  - Existing tables remain exactly `funding_partition_manifest` and `funding_rates_v2`; no provenance migration metadata/tables were created.
  - Funding rows: 1,614; manifests: 3.
- No production migration, live API collection, feed activation, scheduled-task modification, or trading/execution wiring was performed.
