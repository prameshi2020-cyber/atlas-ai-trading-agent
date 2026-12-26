from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_pytest_and_project_runner_keep_temp_storage_on_project_drive():
    pytest_config = (ROOT / "pytest.ini").read_text(encoding="utf-8")
    runner = (ROOT / "run_python.ps1").read_text(encoding="utf-8")

    assert "--basetemp=E:/ATLAS/tmp/pytest" in pytest_config
    assert "cache_dir = E:/ATLAS/tmp/pytest-cache" in pytest_config
    for variable in ("TEMP", "TMP", "TMPDIR", "PYTHONPYCACHEPREFIX"):
        assert f"$env:{variable} =" in runner
    assert "Join-Path $ProjectRoot 'tmp'" in runner


def test_scheduled_and_daily_scripts_use_project_temp_root():
    daily = (ROOT / "scripts" / "run_daily_trend_advisory.ps1").read_text(encoding="utf-8")
    tasks = (ROOT / "scripts" / "register_market_tasks.ps1").read_text(encoding="utf-8")
    verify = (ROOT / "scripts" / "verify_phase_g.ps1").read_text(encoding="utf-8")

    assert "Join-Path $repoRoot 'tmp'" in daily
    assert 'Join-Path $repoRoot "tmp\\core3_radar_stage"' in daily
    assert "temp=root+r'\\tmp'" in tasks
    assert "$TempRoot = Join-Path $Root 'tmp'" in verify


def test_all_canonical_direct_python_launchers_route_temp_to_project_drive():
    powershell_launchers = (
        ROOT / "scripts" / "verify.ps1",
        ROOT / "scripts" / "verify_phase_g.ps1",
        ROOT / "scripts" / "run_operator_digest_task.ps1",
        ROOT / "get_atlas_snapshot.ps1",
    )
    for path in powershell_launchers:
        source = path.read_text(encoding="utf-8").lower().replace(" ", "")
        for variable in ("TEMP", "TMP", "TMPDIR", "PYTHONPYCACHEPREFIX"):
            assert f"$env:{variable.lower()}=" in source, path

    command_launchers = (
        ROOT / "scripts" / "run_dashboard.cmd",
        ROOT / "scripts" / "run_market_feed.cmd",
    )
    for path in command_launchers:
        source = path.read_text(encoding="utf-8").lower().replace(" ", "")
        for variable in ("TEMP", "TMP", "TMPDIR", "PYTHONPYCACHEPREFIX"):
            assert rf'set"{variable.lower()}=e:\atlas\tmp' in source, path
        assert r'set"pythonpath=e:\atlas"' in source, path


def test_production_database_path_and_read_only_test_guard_are_unchanged():
    connection = (ROOT / "app" / "database" / "connection.py").read_text(encoding="utf-8")
    conftest = (ROOT / "tests" / "conftest.py").read_text(encoding="utf-8")

    assert 'DATA_DIR = PROJECT_ROOT / "data"' in connection
    assert 'DATABASE_PATH = DATA_DIR / "atlas.db"' in connection
    assert 'PRODUCTION_DATABASE_PATH = PROJECT_ROOT / "data" / "atlas.db"' in conftest
    assert "sqlite3.connect = _guarded_connect" in conftest
    assert "after_hash == before_hash" in conftest
    assert "mode=ro" in conftest
