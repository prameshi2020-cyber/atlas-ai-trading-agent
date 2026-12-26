# Phase F — Step 13: Read-Only Source Integrity Audit

Status: **implemented; focused regression tests passing**
Date: 2026-12-24

## Deliverables

- `app/market/funding_provenance_audit.py`: read-only audit engine; accepts an existing SQLite connection and issues only SELECT/PRAGMA statements.
- `app/market/funding_provenance_audit_cli.py`: command-line wrapper that opens the requested DB with SQLite `mode=ro`.
- Tests added to `tests/test_funding_provenance_v2_store.py`.

## Checks performed

1. Recompute SHA-256 from each exact raw source response BLOB.
2. Compare byte length, stored digest, 5 MiB per-batch bound, and authenticity scope.
3. Recompute deterministic source IDs from the persisted source identity fields.
4. Parse contract snapshot metadata JSON and recompute deterministic snapshot IDs.
5. Verify contract raw-response hash/length and UNKNOWN-only historical semantics.
6. Verify funding-event source links agree on exchange/symbol and event timestamps fall within any explicit source request bounds.
7. Verify manifest source links agree on exchange/symbol, manifest windows parse as positive ordered Unix-second ranges, and request ranges intersect the linked partition.
8. Report unlinked source batches as warnings rather than failures; this is important for incomplete or intentionally metadata-only captures.
9. Run SQLite integrity_check and foreign_key_check.

The report distinguishes hard integrity violations from warnings. Lifetime raw-byte accumulation above 50 MiB is a warning only: the 50 MiB limit is per ingestion run, not a lifetime DB cap.

## CLI

```powershell
Set-Location E:\ATLAS
.\.venv\Scripts\python.exe -m app.market.funding_provenance_audit_cli --db "E:\path\to\migrated.sqlite"
```

Exit code 0 = PASS; exit code 2 = integrity FAIL. The CLI refuses nonexistent paths and opens the database read-only.

## Tests

Focused Phase F regression command:
```powershell
python -m pytest tests/test_funding_provenance_v2_store.py tests/test_funding_provenance_migration.py tests/test_funding_provenance_store.py tests/test_funding_provenance.py tests/test_funding_history.py -q
```

Result after the final audit checks and restore drill: **50 passed**.

Full repository regression (run before the final restore-test addition): **2,139 passed in 631.82 seconds**. The final focused Phase F suite, including the restore test and final manifest-to-event consistency check, passed separately with 50 tests.

Audit-specific coverage includes a valid source chain, same-length raw-response tampering (the schema length CHECK remains satisfied but SHA-256 detects it), unlinked-batch warnings, and restoration from a verified SQLite backup after deliberate corruption.

## CLI smoke test

The CLI was executed against a disposable migrated copy of the real Shadow DB:
- exit code: 0
- report status: PASS
- read_only: true
- source batches / row links / manifest links / contract snapshots: all zero, as expected for a fresh schema-only migration.

## Safety boundary

All mutation and restore tests operate on disposable SQLite backup copies. The audit engine itself is read-only, and the CLI opens the target with SQLite `mode=ro`. No API request, live ingestion, production migration, feed wiring, or cutover was performed.

## Step 13 exit status

**Step 13 is complete.** The full repository suite passed 2,139 tests; the final focused Phase F regression, including the last audit consistency check and backup-restore drill, passed 50 tests. Python compileall passed. The CLI smoke test returned PASS on a disposable migrated copy.

## Remaining work

1. Review exact timestamp/range semantics against provider pagination behavior before feed integration.
2. Perform a separate integration review of feed-service wiring and its operational failure modes.
3. Keep production migration, API capture, and cutover as separate approval gates.
