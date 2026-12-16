"""Unit tests for the two-layer production-database guard in conftest.

Layer 1: in-process ``sqlite3.connect`` blocker rejecting read-write
opens of ``data/atlas.db`` (always active during a pytest session).
Layer 2: opt-in ``--allow-live-db-writer`` hash-assertion bypass.

Loading ``tests/conftest.py`` via importlib keeps these tests
independent of pytest's conftest module naming on sys.path.
"""

from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys
from pathlib import Path
from urllib.parse import quote

import pytest

_CONFTEST_PATH = Path(__file__).resolve().parent / "conftest.py"
_spec = importlib.util.spec_from_file_location("atlas_tests_conftest", _CONFTEST_PATH)
assert _spec is not None and _spec.loader is not None
_conftest = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _conftest
_spec.loader.exec_module(_conftest)

PRODUCTION_DATABASE_PATH = _conftest.PRODUCTION_DATABASE_PATH
_is_production_db_target = _conftest._is_production_db_target


def _prod_uri(mode: str, *, leading_slash: bool = False) -> str:
    posix = PRODUCTION_DATABASE_PATH.resolve().as_posix()
    if posix.startswith("//?/"):
        posix = posix[4:]
    prefix = "/" if leading_slash else ""
    return f"file:{prefix}{quote(posix, safe='/:')}?mode={mode}"


# --- _is_production_db_target: raw paths -------------------------------------


def test_raw_path_str_targets_production():
    assert _is_production_db_target(str(PRODUCTION_DATABASE_PATH)) == (True, False)


def test_raw_path_path_object_targets_production():
    assert _is_production_db_target(PRODUCTION_DATABASE_PATH) == (True, False)


def test_raw_path_bytes_targets_production():
    assert _is_production_db_target(os.fsencode(PRODUCTION_DATABASE_PATH)) == (
        True,
        False,
    )


@pytest.mark.skipif(os.name != "nt", reason="case-insensitive paths are Windows-specific")
def test_raw_path_case_insensitive_on_windows():
    lowered = str(PRODUCTION_DATABASE_PATH).lower()
    assert _is_production_db_target(lowered) == (True, False)


def test_memory_and_empty_paths_do_not_target_production():
    assert _is_production_db_target(":memory:") == (False, False)
    assert _is_production_db_target("") == (False, False)
    assert _is_production_db_target(None) == (False, False)


def test_tmp_path_does_not_target_production(tmp_path):
    target = tmp_path / "test.db"
    assert _is_production_db_target(str(target)) == (False, False)
    assert _is_production_db_target(target) == (False, False)


# --- _is_production_db_target: URIs --------------------------------------------


def test_read_only_uri_targets_production():
    assert _is_production_db_target(_prod_uri("ro"), uri=True) == (True, True)


@pytest.mark.parametrize("mode", ["rw", "rwc"])
def test_read_write_uri_targets_production(mode):
    assert _is_production_db_target(_prod_uri(mode), uri=True) == (True, False)


def test_uri_with_windows_leading_slash_targets_production():
    assert _is_production_db_target(
        _prod_uri("ro", leading_slash=True), uri=True
    ) == (True, True)


def test_tmp_ro_uri_reports_not_production(tmp_path):
    target = (tmp_path / "test.db").resolve().as_posix()
    uri = f"file:{quote(target, safe='/:')}?mode=ro"
    targets, is_ro = _is_production_db_target(uri, uri=True)
    assert targets is False
    assert is_ro is True


def test_file_uri_without_uri_flag_is_treated_as_raw_path():
    # uri=False: no URI parsing, the literal string does not resolve
    # to the production path.
    targets, is_ro = _is_production_db_target(_prod_uri("ro"))
    assert targets is False
    assert is_ro is False


# --- Layer 1: live in-session sqlite3.connect blocker -------------------------


def test_live_guard_blocks_path_object_connect():
    with pytest.raises(RuntimeError, match="read-write mode"):
        sqlite3.connect(PRODUCTION_DATABASE_PATH)


def test_live_guard_blocks_str_connect():
    with pytest.raises(RuntimeError, match="read-write mode"):
        sqlite3.connect(str(PRODUCTION_DATABASE_PATH))


@pytest.mark.parametrize("mode", ["rw", "rwc"])
def test_live_guard_blocks_read_write_uri_connect(mode):
    with pytest.raises(RuntimeError, match="read-write mode"):
        sqlite3.connect(_prod_uri(mode), uri=True)


def test_live_guard_allows_memory_and_tmp_connects(tmp_path):
    memory = sqlite3.connect(":memory:")
    try:
        assert memory.execute("SELECT 1").fetchone() == (1,)
    finally:
        memory.close()

    tmp_db = tmp_path / "ok.db"
    conn = sqlite3.connect(tmp_db)
    try:
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.commit()
    finally:
        conn.close()
    assert tmp_db.exists()


def test_live_guard_allows_read_only_uri_connect():
    if not PRODUCTION_DATABASE_PATH.exists():
        pytest.skip("production database not present")
    conn = sqlite3.connect(_prod_uri("ro"), uri=True)
    try:
        assert conn.execute("SELECT 1").fetchone() == (1,)
    finally:
        conn.close()


# --- Layer 2: --allow-live-db-writer CLI option --------------------------------


def test_allow_live_db_writer_option_registered(pytestconfig):
    # Registered by pytest_addoption in conftest; value is True only
    # when the flag (or env bypass at fixture level) is supplied.
    value = pytestconfig.getoption("--allow-live-db-writer")
    assert isinstance(value, bool)
    assert hasattr(pytestconfig.option, "allow_live_db_writer")
