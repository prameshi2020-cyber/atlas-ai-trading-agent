import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from app.analysis.intent_audit import build_intent_audit_from_db, main

PROJECT_ROOT = Path(__file__).resolve().parents[1]

EMPTY_AUDIT = {
    "total_intents": 0,
    "by_status": {},
    "by_symbol": {},
    "rejection_reasons": [],
    "execution_latency_seconds": {"count": 0, "avg": None, "min": None, "max": None},
}


def _create_intent_db(path: Path) -> Path:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_intents (
                intent_id TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                decision_timestamp TEXT NOT NULL,
                source_candle_timestamp TEXT NOT NULL,
                status TEXT NOT NULL,
                atr REAL,
                created_at TEXT NOT NULL,
                executed_at TEXT,
                trade_id TEXT,
                reason TEXT
            )
            """
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _insert_intent(conn, intent_id, symbol, status, created_at, executed_at=None, reason=None):
    conn.execute(
        """
        INSERT INTO pending_intents (
            intent_id, symbol, side, decision_timestamp,
            source_candle_timestamp, status, atr, created_at,
            executed_at, trade_id, reason
        ) VALUES (?, ?, 'LONG', ?, ?, ?, 1.5, ?, ?, NULL, ?)
        """,
        (
            intent_id,
            symbol,
            created_at,
            created_at,
            status,
            created_at,
            executed_at,
            reason,
        ),
    )


def _create_populated_db(path: Path) -> Path:
    _create_intent_db(path)
    conn = sqlite3.connect(str(path))
    try:
        # EXECUTED x4: two valid latencies (60s, 210s), one negative, one invalid.
        _insert_intent(conn, "i1", "BTCUSDT", "EXECUTED",
                       "2026-12-15T10:00:00+00:00", "2026-12-15T10:01:00+00:00")
        _insert_intent(conn, "i2", "BTCUSDT", "EXECUTED",
                       "2026-12-15T10:02:00+00:00", "2026-12-15T10:05:30+00:00")
        _insert_intent(conn, "i3", "ETHUSDT", "EXECUTED",
                       "2026-12-15T11:00:00+00:00", "2026-12-15T10:59:00+00:00")
        _insert_intent(conn, "i4", "ETHUSDT", "EXECUTED",
                       "2026-12-15T12:00:00+00:00", "not-a-time")
        # FAILED x3: shared reason x2, null reason x1.
        _insert_intent(conn, "i5", "BTCUSDT", "FAILED",
                       "2026-12-15T09:00:00+00:00",
                       reason="broker rejected: insufficient cash")
        _insert_intent(conn, "i6", "ETHUSDT", "FAILED",
                       "2026-12-15T09:05:00+00:00",
                       reason="broker rejected: insufficient cash")
        _insert_intent(conn, "i7", "SOLUSDT", "FAILED",
                       "2026-12-15T09:10:00+00:00", reason=None)
        # EXPIRED x2: one before the since-filter date, one blank reason.
        _insert_intent(conn, "i8", "BTCUSDT", "EXPIRED",
                       "2026-12-14T23:00:00+00:00",
                       reason="intent expired before execution")
        _insert_intent(conn, "i9", "ETHUSDT", "EXPIRED",
                       "2026-12-15T13:00:00+00:00", reason="   ")
        # Non-terminal / cancelled (never counted as rejections).
        _insert_intent(conn, "i10", "SOLUSDT", "PENDING",
                       "2026-12-15T14:00:00+00:00")
        _insert_intent(conn, "i11", "SOLUSDT", "EXECUTING",
                       "2026-12-15T14:05:00+00:00")
        _insert_intent(conn, "i12", "ETHUSDT", "CANCELLED",
                       "2026-12-15T14:10:00+00:00", reason="operator cancelled")
        conn.commit()
    finally:
        conn.close()
    return path


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_empty_pending_intents_returns_empty_structures(tmp_path):
    db_path = _create_intent_db(tmp_path / "empty.db")

    assert build_intent_audit_from_db(db_path) == EMPTY_AUDIT


def test_missing_pending_intents_table_returns_empty_structures(tmp_path):
    db_path = tmp_path / "no_intents.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()

    assert build_intent_audit_from_db(db_path) == EMPTY_AUDIT


def test_grouping_by_status_symbol_reason_and_latency(tmp_path):
    db_path = _create_populated_db(tmp_path / "populated.db")

    audit = build_intent_audit_from_db(db_path)

    assert audit["total_intents"] == 12
    assert audit["by_status"] == {
        "CANCELLED": 1,
        "EXECUTED": 4,
        "EXECUTING": 1,
        "EXPIRED": 2,
        "FAILED": 3,
        "PENDING": 1,
    }
    assert audit["by_symbol"] == {
        "BTCUSDT": {"EXECUTED": 2, "EXPIRED": 1, "FAILED": 1},
        "ETHUSDT": {"CANCELLED": 1, "EXECUTED": 2, "EXPIRED": 1, "FAILED": 1},
        "SOLUSDT": {"EXECUTING": 1, "FAILED": 1, "PENDING": 1},
    }

    # FAILED + EXPIRED = 5 rejected; null/blank reasons -> "unspecified".
    # Ranked count desc, then reason asc for ties.
    assert audit["rejection_reasons"] == [
        {"reason": "broker rejected: insufficient cash", "count": 2, "percentage": pytest.approx(40.0)},
        {"reason": "unspecified", "count": 2, "percentage": pytest.approx(40.0)},
        {"reason": "intent expired before execution", "count": 1, "percentage": pytest.approx(20.0)},
    ]

    # Only i1 (60s) and i2 (210s) have valid non-negative latencies.
    latency = audit["execution_latency_seconds"]
    assert latency["count"] == 2
    assert latency["avg"] == pytest.approx(135.0)
    assert latency["min"] == pytest.approx(60.0)
    assert latency["max"] == pytest.approx(210.0)


def test_no_valid_latency_yields_none_values(tmp_path):
    db_path = _create_intent_db(tmp_path / "no_latency.db")
    conn = sqlite3.connect(str(db_path))
    try:
        _insert_intent(conn, "x1", "BTCUSDT", "PENDING", "2026-12-15T10:00:00+00:00")
        _insert_intent(conn, "x2", "BTCUSDT", "FAILED", "2026-12-15T10:01:00+00:00",
                       reason="no cash")
        conn.commit()
    finally:
        conn.close()

    audit = build_intent_audit_from_db(db_path)

    assert audit["execution_latency_seconds"] == {
        "count": 0, "avg": None, "min": None, "max": None
    }
    assert audit["rejection_reasons"] == [
        {"reason": "no cash", "count": 1, "percentage": pytest.approx(100.0)}
    ]


def test_since_created_at_filtering(tmp_path):
    db_path = _create_populated_db(tmp_path / "since.db")

    audit = build_intent_audit_from_db(
        db_path, since_created_at="2026-12-15T00:00:00+00:00"
    )

    # i8 (created 2026-12-14) drops out everywhere.
    assert audit["total_intents"] == 11
    assert audit["by_status"]["EXPIRED"] == 1
    assert audit["by_symbol"]["BTCUSDT"] == {"EXECUTED": 2, "FAILED": 1}
    assert audit["rejection_reasons"] == [
        {"reason": "broker rejected: insufficient cash", "count": 2, "percentage": pytest.approx(50.0)},
        {"reason": "unspecified", "count": 2, "percentage": pytest.approx(50.0)},
    ]
    # Latency rows i1/i2 are on 2026-12-15 and remain.
    assert audit["execution_latency_seconds"]["count"] == 2
    assert audit["execution_latency_seconds"]["avg"] == pytest.approx(135.0)


def test_strict_read_only_guarantee(tmp_path):
    db_path = _create_populated_db(tmp_path / "readonly.db")
    before_hash = _file_sha256(db_path)
    before_mtime_ns = db_path.stat().st_mtime_ns

    audit = build_intent_audit_from_db(db_path)
    assert audit["total_intents"] == 12

    assert _file_sha256(db_path) == before_hash
    assert db_path.stat().st_mtime_ns == before_mtime_ns
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db_path) + suffix).exists()


def test_missing_db_and_invalid_since_rejected(tmp_path):
    with pytest.raises(FileNotFoundError):
        build_intent_audit_from_db(tmp_path / "missing.db")

    db_path = _create_populated_db(tmp_path / "invalid.db")
    with pytest.raises(ValueError):
        build_intent_audit_from_db(db_path, since_created_at="not-a-timestamp")


def test_cli_main_markdown_and_json(tmp_path, capsys):
    db_path = _create_populated_db(tmp_path / "cli.db")

    assert main(["--db", str(db_path)]) == 0
    markdown = capsys.readouterr().out
    assert "By Status" in markdown
    assert "By Symbol" in markdown
    assert "Rejection Reasons" in markdown
    assert "Execution Latency" in markdown
    assert "BTCUSDT" in markdown
    assert "unspecified" in markdown
    assert "broker rejected: insufficient cash" in markdown

    assert (
        main(
            [
                "--db",
                str(db_path),
                "--since",
                "2026-12-15T00:00:00+00:00",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["total_intents"] == 11
    assert payload["by_status"]["EXPIRED"] == 1
    assert payload["execution_latency_seconds"]["avg"] == pytest.approx(135.0)


def test_cli_subprocess_module_entrypoint(tmp_path):
    db_path = _create_populated_db(tmp_path / "subprocess.db")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.analysis.intent_audit",
            "--db",
            str(db_path),
            "--json",
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["total_intents"] == 12
    assert payload["by_symbol"]["SOLUSDT"] == {
        "EXECUTING": 1,
        "FAILED": 1,
        "PENDING": 1,
    }
    assert payload["execution_latency_seconds"]["max"] == pytest.approx(210.0)
