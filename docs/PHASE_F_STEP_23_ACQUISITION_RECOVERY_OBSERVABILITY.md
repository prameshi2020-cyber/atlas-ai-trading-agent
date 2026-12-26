# Phase F / Step 23 — Acquisition Recovery Observability

## Purpose

Add a read-only report layer for checkpoint acquisition runs. It is intentionally separate from collectors, feeds, scheduling, strategy, risk state, and execution.

## Deliverables

- `app/market/funding_acquisition_observability.py`: `build_acquisition_recovery_report(...)` accepts caller-owned SQLite connections and performs SELECT/PRAGMA inspection only.
- `app/market/funding_acquisition_observability_cli.py`: read-only CLI; opens checkpoint and optional provenance DB using SQLite `mode=ro` plus `PRAGMA query_only=ON`.
- `tests/test_funding_acquisition_observability.py`: regression tests for read-only behavior, pending recovery, coverage gaps, cadence-based event gaps, tampering, duplicate source IDs, conflicting reconciliation markers, and invalid inputs.

## Report contents

- Run identity, requested interval, provider limit, boundary semantics, and stored run status.
- Per-leaf state, raw-response SHA-256/length integrity, durable-envelope digest/shape integrity, and reconciliation marker status.
- Pending acquisition ranges and unregistered gaps in requested-range coverage.
- Duplicate/reused source IDs across checkpoint leaves, including whether distinct raw digests were observed.
- Optional provenance audit and read-back verification of source batch raw bytes.
- Optional event-gap analysis when the caller supplies an independently verified `expected_interval_seconds`.
- Explicit `health` (`OK`, `WARN`, `FAIL`) and `recovery_status` (`RECONCILED`, `PARTIAL`).

## Gap semantics

Coverage gaps mean seconds in the requested run interval that are not covered by any registered checkpoint leaf. Event gaps are only assessed when a verified cadence is explicitly supplied; the report does not infer a provider funding interval. Reported missing event slots are lower-bound estimates based on timestamp deltas.

## CLI usage

```powershell
Set-Location E:\ATLAS
& .\.venv\Scripts\python.exe -m app.market.funding_acquisition_observability_cli `
  --checkpoint-db E:\path\to\checkpoint.sqlite `
  --run-id YOUR_RUN_ID `
  --provenance-db E:\path\to\funding_history_v2.sqlite
```

Add `--expected-interval-seconds N` only when the interval has been verified independently. The provenance DB argument is optional; without it, the report assesses checkpoint integrity and recorded reconciliation markers but does not independently re-audit provenance.

CLI exit code: `0` for `OK` or `WARN`, `2` for `FAIL`. Missing files, missing runs, or unsupported schemas raise an error rather than creating or initializing a database.

## Safety and verification

- The report function never initializes or migrates schema and does not commit or mutate either connection.
- The CLI opens supplied DBs in read-only mode and enables query-only mode.
- No network calls, collector/feed integration, scheduled-task changes, or production cutover.
- No writes to `atlas.db`, `market_feed.sqlite`, or the production Shadow DB.

## Verification results

- Focused observability + checkpoint + reconciliation suite: **24 passed**.
- Full repository suite: **2,172 passed in 667.77 seconds** (exit code 0).
- `compileall -q app tests`: passed.
- CLI smoke test against a disposable temporary checkpoint DB: produced the expected `WARN` / `PARTIAL` report for one pending leaf and exited successfully.
- Production Shadow DB remained read-only and unchanged: SHA256 `2f6db1817aeb75ec1362ad947a4929f7800b8bf31485cf61e1756b5ca26fe3c9`; integrity `ok`; FK violations `0`; funding rows `1,614`; manifests `3`.
- No writes to `atlas.db`, `market_feed.sqlite`, or the real Shadow DB.


## Final hardening (2026-12-25)

- Detects overlapping or out-of-request checkpoint ranges and reconciliation markers attached to pending/non-complete leaves.
- Provenance read-back compares exact BLOB bytes with checkpoint bytes, in addition to digest and byte length.
- Added regression tests for overlap tampering and stale reconciliation markers.
