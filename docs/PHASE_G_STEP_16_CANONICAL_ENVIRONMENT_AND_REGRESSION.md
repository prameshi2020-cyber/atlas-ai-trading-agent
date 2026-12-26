# ATLAS Phase G — Step 16: Canonical Environment and Full Regression

Date: 2026-12-25
Status: Implemented; canonical venv full regression after Step 15 passed.

## Objective

Make the project's test and verification environment explicit so a global Python installation cannot silently select the fallback settings backend and produce misleading test failures.

## Canonical environment

- Interpreter: `E:\ATLAS\.venv\Scripts\python.exe`
- Python: 3.12.10
- `pydantic-settings`: 2.15.0
- `pydantic`: 2.13.4

A prior full-suite run invoked the machine-global Python 3.12 interpreter, which did not have Pydantic or pydantic-settings installed. The settings module correctly selected its dependency-free fallback, but two tests explicitly require the project's pydantic-settings backend. No application code was changed to suppress those checks. The full suite was rerun with the canonical project virtual environment.

## Full regression

Command:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Canonical venv full regression after Step 15: **2,218 passed in 716.32 seconds; exit code 0**. The subsequent Step 17 changes are being covered by a new full run via `scripts/verify_phase_g.ps1`.

## Verification entrypoint

Added `scripts/verify_phase_g.ps1`.

It:

1. Requires the project `.venv` interpreter.
2. Checks Python and pydantic-settings availability.
3. Runs the full test suite unless `-SkipFullTests` is supplied.
4. Validates the knowledge registry.
5. Runs the retrieval benchmark and fails if the report is not passing.
6. Runs the source-freshness audit using the current date.
7. Runs compileall and `git diff --check`.

Smoke test:

```powershell
.\scripts\verify_phase_g.ps1 -SkipFullTests
```

Result: **PHASE_G_VERIFICATION_OK**.

## Current final checks

- Knowledge registry: valid; 30 entries / 51 sources; no unresolved or unreferenced IDs.
- Retrieval benchmark: 41 cases; top-1 100%, Recall@3 100%, MRR 1.00, zero failures.
- Source freshness: 42 current, 9 unknown, 0 stale, 0 needs-review, 0 invalid-future-date.
- Compileall: passed.
- `git diff --check`: passed; Git emitted line-ending normalization warnings only.
- Shadow DB SHA-256 matches the recorded baseline exactly: `2f6db1817aeb75ec1362ad947a4929f7800b8bf31485cf61e1756b5ca26fe3c9`.

## Safety decision

**Advisory-only. Execution authority: none.** No production migration, live capture, trading connection, or operational database write was enabled.
