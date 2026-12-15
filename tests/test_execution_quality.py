import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from app.analysis.execution_quality import (
    build_execution_quality_from_db,
    format_execution_quality_markdown,
    main,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _ts(minute: int) -> str:
    return f"2026-12-15T10:{minute:02d}:00+00:00"


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS market_candles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume REAL NOT NULL,
            timestamp TEXT NOT NULL,
            UNIQUE(symbol, timeframe, timestamp)
        );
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
        """
    )


def _insert_trade(conn, symbol, side, quantity, entry_price, exit_price,
                  entry_time, exit_time, pnl, fee, exit_reason, status="CLOSED"):
    conn.execute(
        """
        INSERT INTO trade_journal (
            symbol, side, quantity, entry_price, exit_price,
            entry_time, exit_time, pnl, fee, status, exit_reason
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (symbol, side, quantity, entry_price, exit_price,
         entry_time, exit_time, pnl, fee, status, exit_reason),
    )


def _create_populated_db(path: Path) -> Path:
    conn = sqlite3.connect(str(path))
    try:
        _create_schema(conn)
        # BTC 1m candles all closing at 100.0 (10:00-10:03) so every
        # slippage bps value is a round hand-computable number.
        for minute in range(4):
            conn.execute(
                """
                INSERT INTO market_candles (
                    symbol, timeframe, open, high, low, close, volume, timestamp
                ) VALUES ('BTCUSDT', '1m', 100.0, 101.0, 99.0, 100.0, 1.0, ?)
                """,
                (_ts(minute),),
            )

        # T1 LONG: entry +200bps adverse, exit +200bps, fee 100bps.
        _insert_trade(conn, "BTCUSDT", "LONG", 1.0, 102.0, 98.0,
                      _ts(0), _ts(1), pnl=10.0, fee=2.04, exit_reason="take_profit")
        # T2 SHORT: entry +200bps adverse, exit +300bps, fee 100bps.
        _insert_trade(conn, "BTCUSDT", "SHORT", 2.0, 98.0, 103.0,
                      _ts(2), _ts(3), pnl=-20.0, fee=3.92, exit_reason="stop_loss")
        # T3 LONG at candle closes: zero slippage, fee 50bps.
        _insert_trade(conn, "BTCUSDT", "LONG", 1.0, 100.0, 100.0,
                      _ts(1), _ts(2), pnl=0.0, fee=1.0, exit_reason="stop_loss")
        # T4 ETH: no candles at all (unmatched), fee 50bps, null reason.
        _insert_trade(conn, "ETHUSDT", "LONG", 1.0, 50.0, 60.0,
                      "2027-01-01T00:00:00+00:00", "2026-12-15T09:00:00+00:00",
                      pnl=5.0, fee=0.5, exit_reason=None)
        # T5 BTC qty 0: fee bps invalid; entry candle missing (10:09),
        # exit matched at zero slippage; negative duration excluded.
        _insert_trade(conn, "BTCUSDT", "LONG", 0.0, 100.0, 100.0,
                      _ts(9), _ts(1), pnl=3.0, fee=1.0, exit_reason="take_profit")
        # OPEN row ignored everywhere.
        _insert_trade(conn, "BTCUSDT", "LONG", 1.0, 100.0, 100.0,
                      _ts(0), _ts(1), pnl=999.0, fee=9.9,
                      exit_reason="take_profit", status="OPEN")
        conn.commit()
    finally:
        conn.close()
    return path


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_fee_rate_consistency_bps(tmp_path):
    db_path = _create_populated_db(tmp_path / "fees.db")

    payload = build_execution_quality_from_db(db_path)
    fees = payload["fee_rate_consistency"]

    overall = fees["overall"]
    assert overall["closed_trades"] == 5
    assert overall["valid_fee_trades"] == 4  # T5 qty=0 excluded
    assert overall["avg_entry_exit_fee_bps"] == pytest.approx(75.0)
    assert overall["min_fee_bps"] == pytest.approx(50.0)
    assert overall["max_fee_bps"] == pytest.approx(100.0)

    btc = fees["by_symbol"]["BTCUSDT"]
    assert btc["closed_trades"] == 4
    assert btc["valid_fee_trades"] == 3
    assert btc["avg_entry_exit_fee_bps"] == pytest.approx(250.0 / 3)
    assert btc["min_fee_bps"] == pytest.approx(50.0)
    assert btc["max_fee_bps"] == pytest.approx(100.0)

    eth = fees["by_symbol"]["ETHUSDT"]
    assert eth["closed_trades"] == 1
    assert eth["valid_fee_trades"] == 1
    assert eth["avg_entry_exit_fee_bps"] == pytest.approx(50.0)
    assert eth["min_fee_bps"] == pytest.approx(50.0)
    assert eth["max_fee_bps"] == pytest.approx(50.0)


def test_long_short_entry_exit_slippage_bps(tmp_path):
    db_path = _create_populated_db(tmp_path / "slippage.db")

    payload = build_execution_quality_from_db(db_path)
    slippage = payload["candle_fill_slippage"]

    # Entries: T1 LONG +200, T2 SHORT +200, T3 LONG 0 (T4/T5 unmatched).
    assert slippage["matched_entries"] == 3
    assert slippage["avg_entry_slippage_bps"] == pytest.approx(400.0 / 3)
    # Exits: T1 LONG +200, T2 SHORT +300, T3 LONG 0, T5 LONG 0 (T4 unmatched).
    assert slippage["matched_exits"] == 4
    assert slippage["avg_exit_slippage_bps"] == pytest.approx(125.0)
    # Round trips (both sides matched): T1 400, T2 500, T3 0 -> avg 300.
    assert slippage["avg_round_trip_slippage_bps"] == pytest.approx(300.0)

    json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)


def test_exit_reason_quality(tmp_path):
    db_path = _create_populated_db(tmp_path / "reasons.db")

    payload = build_execution_quality_from_db(db_path)
    reasons = payload["exit_reason_quality"]

    take_profit = reasons["take_profit"]
    assert take_profit["trades"] == 2  # T1 + T5 (OPEN excluded)
    assert take_profit["avg_pnl"] == pytest.approx(6.5)
    assert take_profit["avg_fee"] == pytest.approx(1.52)
    # Only T1 has a valid non-negative duration (60s); T5 is negative.
    assert take_profit["avg_duration_seconds"] == pytest.approx(60.0)

    stop_loss = reasons["stop_loss"]
    assert stop_loss["trades"] == 2
    assert stop_loss["avg_pnl"] == pytest.approx(-10.0)
    assert stop_loss["avg_fee"] == pytest.approx(2.46)
    assert stop_loss["avg_duration_seconds"] == pytest.approx(60.0)

    unknown = reasons["unknown"]
    assert unknown["trades"] == 1
    assert unknown["avg_pnl"] == pytest.approx(5.0)
    assert unknown["avg_fee"] == pytest.approx(0.5)
    assert unknown["avg_duration_seconds"] is None


def test_since_exit_time_filtering(tmp_path):
    db_path = _create_populated_db(tmp_path / "since.db")

    payload = build_execution_quality_from_db(db_path, since_exit_time=_ts(2))

    # Only T2 (exit 10:03) and T3 (exit 10:02) survive.
    overall = payload["fee_rate_consistency"]["overall"]
    assert overall["closed_trades"] == 2
    assert overall["valid_fee_trades"] == 2
    assert overall["avg_entry_exit_fee_bps"] == pytest.approx(75.0)

    slippage = payload["candle_fill_slippage"]
    assert slippage["matched_entries"] == 2
    assert slippage["avg_entry_slippage_bps"] == pytest.approx(100.0)
    assert slippage["matched_exits"] == 2
    assert slippage["avg_exit_slippage_bps"] == pytest.approx(150.0)
    assert slippage["avg_round_trip_slippage_bps"] == pytest.approx(250.0)

    assert set(payload["exit_reason_quality"]) == {"stop_loss"}
    assert payload["exit_reason_quality"]["stop_loss"]["trades"] == 2


def test_unmatched_candles_yield_none_averages(tmp_path):
    db_path = _create_populated_db(tmp_path / "unmatched.db")
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("DROP TABLE market_candles")
        conn.commit()
    finally:
        conn.close()

    payload = build_execution_quality_from_db(db_path)
    slippage = payload["candle_fill_slippage"]
    assert slippage == {
        "matched_entries": 0,
        "avg_entry_slippage_bps": None,
        "matched_exits": 0,
        "avg_exit_slippage_bps": None,
        "avg_round_trip_slippage_bps": None,
    }
    # Fee/exit-reason sections still compute without candles.
    assert payload["fee_rate_consistency"]["overall"]["closed_trades"] == 5
    assert payload["exit_reason_quality"]["take_profit"]["trades"] == 2


def test_empty_and_missing_tables(tmp_path):
    bare = tmp_path / "bare.db"
    sqlite3.connect(str(bare)).close()

    payload = build_execution_quality_from_db(bare)

    assert payload["fee_rate_consistency"] == {
        "overall": {
            "closed_trades": 0,
            "valid_fee_trades": 0,
            "avg_entry_exit_fee_bps": None,
            "min_fee_bps": None,
            "max_fee_bps": None,
        },
        "by_symbol": {},
    }
    assert payload["candle_fill_slippage"]["matched_entries"] == 0
    assert payload["candle_fill_slippage"]["avg_entry_slippage_bps"] is None
    assert payload["candle_fill_slippage"]["avg_round_trip_slippage_bps"] is None
    assert payload["exit_reason_quality"] == {}


def test_missing_db_and_invalid_since_rejected(tmp_path):
    with pytest.raises(FileNotFoundError):
        build_execution_quality_from_db(tmp_path / "missing.db")

    db_path = _create_populated_db(tmp_path / "invalid.db")
    with pytest.raises(ValueError):
        build_execution_quality_from_db(db_path, since_exit_time="not-a-timestamp")


def test_strict_read_only_guarantee(tmp_path):
    db_path = _create_populated_db(tmp_path / "readonly.db")
    before_hash = _file_sha256(db_path)
    before_mtime_ns = db_path.stat().st_mtime_ns

    payload = build_execution_quality_from_db(db_path)
    assert payload["candle_fill_slippage"]["matched_entries"] == 3

    assert _file_sha256(db_path) == before_hash
    assert db_path.stat().st_mtime_ns == before_mtime_ns
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db_path) + suffix).exists()


def test_markdown_format(tmp_path):
    db_path = _create_populated_db(tmp_path / "markdown.db")
    payload = build_execution_quality_from_db(db_path)

    markdown = format_execution_quality_markdown(payload, db_path=db_path)

    assert "Fill Slippage & Execution Quality" in markdown
    assert "Fee Rate Consistency" in markdown
    assert "Candle Fill Slippage" in markdown
    assert "Exit Reason Quality" in markdown
    assert "BTCUSDT" in markdown
    assert "take_profit" in markdown
    assert "stop_loss" in markdown


def test_cli_main_markdown_and_json(tmp_path, capsys):
    db_path = _create_populated_db(tmp_path / "cli.db")

    assert main(["--db", str(db_path)]) == 0
    markdown = capsys.readouterr().out
    assert "Fee Rate Consistency" in markdown
    assert "Candle Fill Slippage" in markdown
    assert "Exit Reason Quality" in markdown
    assert "BTCUSDT" in markdown

    assert (
        main(["--db", str(db_path), "--since", _ts(2), "--json"]) == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["fee_rate_consistency"]["overall"]["closed_trades"] == 2
    assert payload["candle_fill_slippage"]["avg_round_trip_slippage_bps"] == pytest.approx(250.0)


def test_cli_subprocess_module_entrypoint(tmp_path):
    db_path = _create_populated_db(tmp_path / "subprocess.db")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.analysis.execution_quality",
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
    assert payload["fee_rate_consistency"]["overall"]["avg_entry_exit_fee_bps"] == pytest.approx(75.0)
    assert payload["candle_fill_slippage"]["matched_exits"] == 4
    assert payload["exit_reason_quality"]["unknown"]["trades"] == 1
