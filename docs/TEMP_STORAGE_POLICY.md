# ATLAS Temporary Storage Policy

Date: 2026-12-26

## Canonical temporary root

ATLAS-managed Python and pytest processes use:

`E:\ATLAS\tmp`

- `tmp\pytest`: pytest `tmp_path` / `tmp_path_factory` basetemp.
- `tmp\pytest-cache`: persistent pytest cache metadata.
- `tmp\pycache`: Python bytecode cache.
- `tmp\legacy_pytest_archive`: preserved earlier isolated pytest databases and basetemp runs.
- `tmp\legacy_pytest_cache`: preserved former project-root pytest cache metadata.

## Routing configuration

`pytest.ini` pins pytest basetemp and cache to E:.

`run_python.ps1` sets `TEMP`, `TMP`, `TMPDIR`, and `PYTHONPYCACHEPREFIX` for the launched project venv process. Use it for manual Python commands and tests:

```powershell
Set-Location E:\ATLAS
.\run_python.ps1 -PythonArgs @('-m', 'pytest', '-q')
.\run_python.ps1 -PythonArgs @('-m', 'app.knowledge.validation', '--json')
```

`scripts\verify_phase_g.ps1` and `scripts\run_daily_trend_advisory.ps1` set the same per-process environment. Scheduled-task bootstrap in `scripts\register_market_tasks.ps1` also sets all temporary paths and `sys.pycache_prefix` to E:.

The direct launchers scripts/verify.ps1, get_atlas_snapshot.ps1, scripts/run_operator_digest_task.ps1, scripts/run_dashboard.cmd, and scripts/run_market_feed.cmd also set the E: temporary environment. The ATLAS-OperatorDigest-Hourly task now invokes the dedicated E:-routed script instead of an inline command that inherited C: defaults. Scheduled-task bootstrap sets the equivalent Python runtime paths.

**Scope:** Windows' global/user-level TEMP and TMP defaults intentionally remain unchanged. Changing them globally would redirect temporary files for unrelated applications into the ATLAS project. ATLAS entry points above override them for ATLAS processes. A direct Python invocation that bypasses these wrappers may still inherit Windows' C: defaults; use `run_python.ps1`.

## Historical C: artifacts migrated on 2026-12-26

All 23 top-level ATLAS-named items found in `C:\Users\EXO\AppData\Local\Temp` were migrated to:

`E:\ATLAS\test-artifacts\archived-temp\2026-12-26-from-c-temp`

- 2,189 regular files; 1,967 directories; 1,488 internal symlinks.
- 159,719,857 bytes (152.32 MiB).
- File sizes and SHA-256 hashes, directory paths, and symlink targets were verified before source removal.
- Absolute C: symlinks were recreated as relative links within the E: archive. Every target was confirmed internal and present.
- A complete inventory is retained in `MIGRATION_MANIFEST.json`.
- Post-migration check found no ATLAS-prefixed items remaining in the C: Temp root.

The former `C:\Users\EXO\AppData\Local\Temp\pytest-of-EXO` tree was separately preserved under `tmp\legacy_pytest_archive\from_c_drive`: 5,157 files (4,830 isolated synthetic SQLite test databases), 368,616,586 bytes. Its dangling link-only remainder was removed after inspection. The old project-root `.pytest_cache` was moved to `tmp\legacy_pytest_cache`.

The former `temp\pycache` contained only generated `.pyc` files (772 files, about 18.9 MB); it was removed because Python recreates it automatically under `tmp\pycache`.

Other C: temporary folders belonging to `atomic-risk-state-engine` were left untouched because they are part of a separate project. Unrelated Windows/application Temp contents were not changed.

## Same-volume atomic temporary files

The atomic-write helpers in:
- `app\analysis\core3_correlation_radar.py`
- `app\market\cross_exchange.py`
- `app\market\derivatives.py`
- `scripts\update_daily_research_csv.py`

create temporary files beside their final destination before `os.replace`. This is intentional: same-volume placement preserves atomic replacement. Their destinations are already on E:.

## Safety boundaries

- `tests\conftest.py` remains unchanged. It blocks in-process read-write connections to production `data\atlas.db`, allows only explicit read-only URI access, and checks the production DB SHA-256 before and after tests unless the documented live-writer override is used.
- Test databases remain isolated under pytest's E: basetemp.
- No production SQLite path, migration, collector, strategy, risk, broker, execution, or read-only audit rule was changed by this storage work.

## Verification

- Runtime probe through `run_python.ps1`: `tempfile.gettempdir()`, `TEMP`, `TMP`, and `TMPDIR` all resolved to `E:\ATLAS\tmp`; `sys.pycache_prefix` resolved to `E:\ATLAS\tmp\pycache`.
- No ATLAS-prefixed items remain in the C: user Temp root.
- No project-root `.pytest_cache` remains.
- Earlier focused storage/research tests passed. The full Phase G suite is being checked separately; its result is not implied by this storage verification.
