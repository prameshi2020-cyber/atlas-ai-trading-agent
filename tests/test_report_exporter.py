import hashlib
import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from app.analysis.report_exporter import export_soak_report, main

PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXPECTED_HEADINGS = (
    "Account & Risk State",
    "Trade Quality & Expectancy",
    "Friction Breakdown",
    "Intent Counts",
    "Open Positions",
)
TIMESTAMP_RE = re.compile(r"_\d{8}_\d{6}\.(json|md)$")


def _create_journal_and_intents(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS trade_journal (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id TEXT,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            quantity REAL NOT NULL,
            entry_price REAL NOT NULL,
            exit_price REAL NOT NULL,
            entry_time TEXT NOT NULL,
            exit_time TEXT NOT NULL,
            pnl REAL NOT NULL,
            fee REAL NOT NULL,
            status TEXT NOT NULL,
            exit_reason TEXT
        );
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
        );
        """
    )


def _insert_intent(conn, intent_id, symbol, status):
    conn.execute(
        """
        INSERT INTO pending_intents (
            intent_id, symbol, side, decision_timestamp,
            source_candle_timestamp, status, created_at
        ) VALUES (?, ?, 'LONG', '2026-12-14T20:00:00+00:00',
                  '2026-12-14T20:00:00+00:00', ?, '2026-12-14T20:00:00+00:00')
        """,
        (intent_id, symbol, status),
    )


def _insert_journal_trade(conn, **values):
    columns = (
        "trade_id, symbol, side, quantity, entry_price, exit_price,"
        " entry_time, exit_time, pnl, fee, status, exit_reason"
    )
    placeholders = ", ".join("?" for _ in columns.split(","))
    conn.execute(
        f"INSERT INTO trade_journal ({columns}) VALUES ({placeholders})",
        [
            values.get("trade_id"),
            values["symbol"],
            values["side"],
            values["quantity"],
            values["entry_price"],
            values["exit_price"],
            "2026-12-14T20:00:00+00:00",
            "2026-12-14T20:05:00+00:00",
            values["pnl"],
            values["fee"],
            "CLOSED",
            values.get("exit_reason", "TAKE_PROFIT"),
        ],
    )


def _create_minimal_db(path: Path) -> Path:
    conn = sqlite3.connect(str(path))
    try:
        _create_journal_and_intents(conn)
        _insert_journal_trade(
            conn,
            trade_id="win-1",
            symbol="BTCUSDT",
            side="LONG",
            quantity=0.1,
            entry_price=45000.0,
            exit_price=45500.0,
            pnl=49.5,
            fee=0.5,
        )
        _insert_intent(conn, "intent-1", "BTCUSDT", "PENDING")
        conn.commit()
    finally:
        conn.close()
    return path


def _create_full_db(path: Path) -> Path:
    conn = sqlite3.connect(str(path))
    try:
        _create_journal_and_intents(conn)
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS positions (
                symbol TEXT PRIMARY KEY,
                trade_id TEXT,
                side TEXT NOT NULL,
                quantity REAL NOT NULL,
                entry_price REAL NOT NULL,
                entry_time TEXT NOT NULL,
                entry_fee REAL NOT NULL,
                stop_price REAL
            );
            CREATE TABLE IF NOT EXISTS risk_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                equity_peak REAL NOT NULL,
                day_start_equity REAL NOT NULL,
                realized_daily_pnl REAL NOT NULL,
                concurrent_positions INTEGER NOT NULL,
                current_day TEXT,
                halted INTEGER NOT NULL,
                halt_reason TEXT,
                last_known_equity REAL
            );
            CREATE TABLE IF NOT EXISTS paper_account (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                cash REAL NOT NULL
            );
            """
        )
        _insert_journal_trade(
            conn,
            trade_id="trade-eth",
            symbol="ETHUSDT",
            side="SHORT",
            quantity=2.0,
            entry_price=1500.0,
            exit_price=1480.0,
            pnl=38.0,
            fee=2.0,
        )
        _insert_journal_trade(
            conn,
            trade_id="trade-btc",
            symbol="BTCUSDT",
            side="LONG",
            quantity=0.1,
            entry_price=45000.0,
            exit_price=44800.0,
            pnl=-22.0,
            fee=2.0,
            exit_reason="STOP_LOSS",
        )
        _insert_intent(conn, "intent-1", "BTCUSDT", "PENDING")
        _insert_intent(conn, "intent-2", "ETHUSDT", "EXECUTED")
        conn.execute(
            """
            INSERT INTO positions (
                symbol, trade_id, side, quantity, entry_price,
                entry_time, entry_fee, stop_price
            ) VALUES ('BTCUSDT', 'trade-btc-open', 'LONG', 0.1, 45000.0,
                      '2026-12-14T20:00:00+00:00', 4.5, 44000.0)
            """
        )
        conn.execute(
            """
            INSERT INTO positions (
                symbol, trade_id, side, quantity, entry_price,
                entry_time, entry_fee, stop_price
            ) VALUES ('ETHUSDT', 'trade-eth-open', 'SHORT', 2.0, 1500.0,
                      '2026-12-14T20:00:00+00:00', 3.0, 1550.0)
            """
        )
        conn.execute(
            """
            INSERT INTO risk_state (
                id, equity_peak, day_start_equity, realized_daily_pnl,
                concurrent_positions, current_day, halted, halt_reason,
                last_known_equity
            ) VALUES (1, 10500.0, 10000.0, 16.0, 2, '2026-12-14', 1,
                      'daily loss limit exceeded', 10016.0)
            """
        )
        conn.execute("INSERT INTO paper_account (id, cash) VALUES (1, 9500.0)")
        conn.commit()
    finally:
        conn.close()
    return path


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _assert_artifacts(paths, output_dir: Path, prefix: str):
    assert set(paths) == {"json", "markdown"}
    json_path = paths["json"]
    markdown_path = paths["markdown"]
    for artifact, suffix in ((json_path, ".json"), (markdown_path, ".md")):
        assert artifact.exists(), artifact
        assert artifact.parent == output_dir
        assert artifact.suffix == suffix
        assert artifact.name.startswith(f"{prefix}_")
        assert TIMESTAMP_RE.search(artifact.name), artifact.name
        assert artifact.stat().st_size > 0
    assert json_path.stem == markdown_path.stem

    payload = json.loads(json_path.read_text(encoding="utf-8"))
    markdown = markdown_path.read_text(encoding="utf-8")
    for heading in EXPECTED_HEADINGS:
        assert heading in markdown
    return payload, markdown


def test_export_from_minimal_journal_only_db(tmp_path):
    db_path = _create_minimal_db(tmp_path / "minimal.db")
    output_dir = tmp_path / "reports" / "nested"

    paths = export_soak_report(db_path=db_path, output_dir=output_dir)
    payload, markdown = _assert_artifacts(paths, output_dir, "soak_report")

    # Journal-only metrics: single win, no losses -> profit factor null.
    assert payload["trade_quality"]["closed_trades"] == 1
    assert payload["trade_quality"]["expectancy"]["wins"] == 1
    assert payload["trade_quality"]["expectancy"]["losses"] == 0
    assert payload["trade_quality"]["profit_factor"] is None
    assert payload["friction"]["total_fees"] == pytest.approx(0.5)
    assert payload["intent_counts"] == {"PENDING": 1}

    # Absent full-schema tables degrade gracefully.
    assert payload["risk_state"] is None
    assert payload["paper_account"] is None
    assert payload["cash"] is None
    assert payload["open_positions"] == []
    assert "No `positions` table present" in markdown
    assert "PENDING" in markdown
    assert "n/a" in markdown


def test_export_from_full_paper_trading_db(tmp_path):
    db_path = _create_full_db(tmp_path / "full.db")
    output_dir = tmp_path / "out"

    paths = export_soak_report(
        db_path=db_path, output_dir=output_dir, prefix="soak_report"
    )
    payload, markdown = _assert_artifacts(paths, output_dir, "soak_report")

    quality = payload["trade_quality"]
    assert quality["closed_trades"] == 2
    assert quality["expectancy"]["wins"] == 1
    assert quality["expectancy"]["losses"] == 1
    assert quality["profit_factor"] == pytest.approx(38.0 / 22.0)
    assert quality["payoff_ratio"] == pytest.approx(38.0 / 22.0)
    assert quality["drawdown"]["max_drawdown"] == pytest.approx(22.0)

    friction = payload["friction"]
    assert friction["total_fees"] == pytest.approx(4.0)
    assert friction["total_slippage"] > 0.0
    assert friction["total_friction"] == pytest.approx(
        friction["total_fees"] + friction["total_slippage"]
    )

    assert payload["intent_counts"] == {"EXECUTED": 1, "PENDING": 1}
    assert payload["intents_by_status"] == {"EXECUTED": 1, "PENDING": 1}

    assert payload["cash"] == pytest.approx(9500.0)
    assert payload["paper_account"]["cash"] == pytest.approx(9500.0)
    assert payload["risk_state"]["halted"] is True
    assert payload["risk_state"]["halt_reason"] == "daily loss limit exceeded"
    assert payload["risk_state"]["equity_peak"] == pytest.approx(10500.0)
    assert payload["risk_state"]["realized_daily_pnl"] == pytest.approx(16.0)

    symbols = [row["symbol"] for row in payload["open_positions"]]
    assert symbols == ["BTCUSDT", "ETHUSDT"]
    assert payload["open_positions_count"] == 2

    for token in (
        "BTCUSDT",
        "ETHUSDT",
        "PENDING",
        "EXECUTED",
        "9500.00",
        "daily loss limit exceeded",
    ):
        assert token in markdown


def test_export_is_strictly_read_only(tmp_path):
    db_path = _create_full_db(tmp_path / "readonly.db")
    before_hash = _file_sha256(db_path)
    before_mtime_ns = db_path.stat().st_mtime_ns
    before_entries = set(p.name for p in tmp_path.iterdir())

    paths = export_soak_report(
        db_path=db_path, output_dir=tmp_path / "reports"
    )
    assert paths["json"].exists()
    assert paths["markdown"].exists()

    assert _file_sha256(db_path) == before_hash
    assert db_path.stat().st_mtime_ns == before_mtime_ns
    after_entries = set(p.name for p in tmp_path.iterdir())
    assert after_entries == before_entries | {"reports"}
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db_path) + suffix).exists()


def test_export_missing_db_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        export_soak_report(
            db_path=tmp_path / "missing.db",
            output_dir=tmp_path / "reports",
        )


def test_cli_main_creates_reports(tmp_path):
    db_path = _create_full_db(tmp_path / "cli.db")
    output_dir = tmp_path / "cli-out"

    exit_code = main(
        ["--db", str(db_path), "--out-dir", str(output_dir), "--prefix", "soak_report"]
    )

    assert exit_code == 0
    json_files = sorted(output_dir.glob("soak_report_*.json"))
    markdown_files = sorted(output_dir.glob("soak_report_*.md"))
    assert len(json_files) == 1
    assert len(markdown_files) == 1
    payload = json.loads(json_files[0].read_text(encoding="utf-8"))
    assert payload["trade_quality"]["closed_trades"] == 2
    assert "Open Positions" in markdown_files[0].read_text(encoding="utf-8")


def test_cli_subprocess_module_entrypoint(tmp_path):
    db_path = _create_minimal_db(tmp_path / "subprocess.db")
    output_dir = tmp_path / "subprocess-out"

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.analysis.report_exporter",
            "--db",
            str(db_path),
            "--out-dir",
            str(output_dir),
            "--prefix",
            "soak_report",
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "soak_report_" in result.stdout
    json_files = sorted(output_dir.glob("soak_report_*.json"))
    markdown_files = sorted(output_dir.glob("soak_report_*.md"))
    assert len(json_files) == 1
    assert len(markdown_files) == 1
    payload = json.loads(json_files[0].read_text(encoding="utf-8"))
    assert payload["trade_quality"]["closed_trades"] == 1
    assert payload["intent_counts"] == {"PENDING": 1}
