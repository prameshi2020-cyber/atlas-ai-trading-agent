import hashlib
import os
import sqlite3
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from app.database.models import (
    initialize_database,
    initialize_candle_database,
    initialize_position_database,
)
from app.trading.journal import initialize_trade_journal
from app.database.models import initialize_pending_intents_database


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PRODUCTION_DATABASE_PATH = PROJECT_ROOT / "data" / "atlas.db"


def _file_hash(path: Path) -> str | None:
    if not path.exists():
        return None

    digest = hashlib.sha256()

    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)

    return digest.hexdigest()


def pytest_addoption(parser):
    parser.addoption(
        "--allow-live-db-writer",
        action="store_true",
        default=False,
        help=(
            "Skip only the post-session SHA-256 hash assertion on "
            "data/atlas.db when an external live process (e.g. "
            "python -m app.main) is legitimately writing it during "
            "the test run. The in-process write blocker that rejects "
            "read-write opens of the production database stays "
            "strictly active either way."
        ),
    )


def _is_production_db_target(
    database: object, *, uri: bool = False
) -> tuple[bool, bool]:
    """Return ``(targets_prod_db, is_read_only_uri)`` for a connect target.

    Handles ``str``/``Path``/``bytes``/``os.PathLike`` targets. Empty
    paths and ``:memory:`` never target the production database. With
    ``uri=True``, ``file:`` URIs are parsed (percent-decoded, Windows
    leading-slash and ``//?/`` prefixes normalized) and read-only iff
    the ``mode`` query parameter is exactly ``ro``.
    """
    if database is None:
        return (False, False)
    if isinstance(database, (str, bytes, os.PathLike)):
        text = os.fsdecode(database)
    else:
        return (False, False)

    text = text.strip()
    if not text or text == ":memory:":
        return (False, False)

    production = os.path.normcase(str(PRODUCTION_DATABASE_PATH.resolve()))

    if uri and text.lower().startswith("file:"):
        parts = urlsplit(text)
        raw_path = unquote(parts.path)
        if not raw_path or raw_path == ":memory:":
            return (False, False)
        if raw_path.startswith("//?/"):
            raw_path = raw_path[4:]
        elif len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":":
            # file:/E:/... -> E:/...
            raw_path = raw_path[1:]
        is_read_only_uri = "ro" in parse_qs(parts.query).get("mode", [])
        try:
            resolved = Path(raw_path).resolve()
        except (OSError, RuntimeError, ValueError):
            return (False, is_read_only_uri)
        return (os.path.normcase(str(resolved)) == production, is_read_only_uri)

    try:
        resolved = Path(text).resolve()
    except (OSError, RuntimeError, ValueError):
        return (False, False)
    return (os.path.normcase(str(resolved)) == production, False)


@pytest.fixture(scope="session", autouse=True)
def protect_production_database(request):
    """
    Ensure pytest never modifies the production SQLite database.

    Layer 1 (always active): ``sqlite3.connect`` is monkeypatched for
    the whole session so any in-process read-write open of
    ``PRODUCTION_DATABASE_PATH`` raises ``RuntimeError`` immediately;
    read-only URI opens (``mode=ro``) and all other targets pass
    through unchanged.

    Layer 2 (default active, opt-out only): the production database
    is snapshotted (SHA-256) before the session and verified
    unchanged afterwards. ``--allow-live-db-writer`` (or env
    ``ATLAS_ALLOW_LIVE_DB_WRITER=1|true|yes``) skips only this hash
    assertion when an external live process legitimately writes the
    database; Layer 1 remains strictly active.
    """
    allow_live = bool(
        request.config.getoption("--allow-live-db-writer")
    ) or os.getenv("ATLAS_ALLOW_LIVE_DB_WRITER", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }

    before_hash = None if allow_live else _file_hash(PRODUCTION_DATABASE_PATH)

    original_connect = sqlite3.connect

    def _guarded_connect(database, *args, **kwargs):
        targets_prod_db, is_read_only_uri = _is_production_db_target(
            database, uri=bool(kwargs.get("uri", False))
        )
        if targets_prod_db and not is_read_only_uri:
            raise RuntimeError(
                "Tests must not open the production database in "
                f"read-write mode: {PRODUCTION_DATABASE_PATH}. Use the "
                "isolated pytest database (tmp_path) or a read-only "
                "URI (file:...?mode=ro)."
            )
        return original_connect(database, *args, **kwargs)

    sqlite3.connect = _guarded_connect
    try:
        yield
    finally:
        sqlite3.connect = original_connect

    if not allow_live:
        after_hash = _file_hash(PRODUCTION_DATABASE_PATH)

        assert after_hash == before_hash, (
            "PRODUCTION DATABASE WAS MODIFIED DURING TESTS!\n"
            f"Production database: {PRODUCTION_DATABASE_PATH}\n"
            "Tests must use the isolated pytest database."
        )


@pytest.fixture(autouse=True)
def isolated_database(tmp_path, monkeypatch):
    """
    Give every test its own isolated SQLite database.

    Pytest must never read from or write to the production
    data/atlas.db database.
    """
    database_path = tmp_path / "test_atlas.db"

    monkeypatch.setattr(
        "app.database.connection.DATABASE_PATH",
        database_path,
    )

    monkeypatch.setattr(
        "app.database.connection.DATA_DIR",
        tmp_path,
    )

    # Create the complete test database schema.
    initialize_database()
    initialize_candle_database()
    initialize_position_database()
    initialize_pending_intents_database()
    initialize_trade_journal()

    yield database_path