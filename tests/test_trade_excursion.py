import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from app.analysis.trade_excursion import (
    build_trade_excursion_from_db,
    format_trade_excursion_markdown,
    main,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]

ZERO_SUMMARY = {
    "closed_trades": 0,
    "covered_trades": 0,
    "uncovered_trades": 0,
    "avg_mfe_pct": None,
    "avg_mae_pct": None,
    "winners_avg_mfe_pct": None,
    "losers_avg_mfe_pct": None,
    "losers_reached_breakeven_count": 0,
    "losers_reached_breakeven_pct": None,
}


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


def _insert_candle(conn, symbol, minute, high, low):
    conn.execute(
        """
        INSERT INTO market_candles (
            symbol, timeframe, open, high, low, close, volume, timestamp
        ) VALUES (?, '1m', ?, ?, ?, ?, 1.0, ?)
        """,
        (symbol, (high + low) / 2.0, high, low, (high + low) / 2.0, _ts(minute)),
    )


def _insert_trade(conn, symbol, side, entry_price, entry_time, exit_time, pnl, status="CLOSED"):
    conn.execute(
        """
        INSERT INTO trade_journal (
            symbol, side, quantity, entry_price, exit_price,
            entry_time, exit_time, pnl, fee, status
        ) VALUES (?, ?, 1.0, ?, ?, ?, ?, ?, 0.1, ?)
        """,
        (symbol, side, entry_price, entry_price, entry_time, exit_time, pnl, status),
    )


def _create_populated_db(path: Path) -> Path:
    conn = sqlite3.connect(str(path))
    try:
        _create_schema(conn)
        # BTC 1m candles 10:00..10:05 (minute, high, low).
        for minute, high, low in [
            (0, 101.0, 99.0),
            (1, 103.0, 100.0),
            (2, 102.0, 98.0),
            (3, 104.0, 101.0),
            (4, 100.0, 97.0),
            (5, 102.0, 100.0),
        ]:
            _insert_candle(conn, "BTCUSDT", minute, high, low)

        # T1 LONG winner: candles 10:00-10:02 -> MFE 3.0%, MAE 2.0%.
        _insert_trade(conn, "BTCUSDT", "LONG", 100.0, _ts(0), _ts(2), pnl=20.0)
        # T2 LONG loser: candles 10:03-10:04 -> MFE 4.0%, MAE 3.0%.
        _insert_trade(conn, "BTCUSDT", "LONG", 100.0, _ts(3), _ts(4), pnl=-10.0)
        # T3 SHORT loser: candles 10:00-10:01 -> MFE 1.0%, MAE 3.0%.
        _insert_trade(conn, "BTCUSDT", "SHORT", 100.0, _ts(0), _ts(1), pnl=-5.0)
        # T4 SHORT winner: candle 10:05 -> MFE 0.0%, MAE 2.0%.
        _insert_trade(conn, "BTCUSDT", "SHORT", 100.0, _ts(5), _ts(5), pnl=3.0)
        # T5 ETH loser with no ETH candles -> uncovered.
        _insert_trade(
            conn, "ETHUSDT", "LONG", 200.0,
            "2026-12-16T10:00:00+00:00", "2026-12-16T10:05:00+00:00", pnl=-8.0,
        )
        # T6 entry_price 0 -> uncovered despite covering candles.
        _insert_trade(conn, "BTCUSDT", "LONG", 0.0, _ts(0), _ts(1), pnl=1.0)
        # T7 unparseable entry_time -> uncovered.
        _insert_trade(conn, "BTCUSDT", "LONG", 100.0, "bad-time", _ts(1), pnl=1.0)
        # OPEN row ignored entirely.
        _insert_trade(conn, "BTCUSDT", "LONG", 100.0, _ts(0), _ts(1), pnl=999.0, status="OPEN")
        conn.commit()
    finally:
        conn.close()
    return path


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_long_short_mfe_mae_math_and_aggregates(tmp_path):
    db_path = _create_populated_db(tmp_path / "populated.db")

    payload = build_trade_excursion_from_db(db_path)

    btc = payload["by_symbol"]["BTCUSDT"]
    assert btc["closed_trades"] == 6  # T1,T2,T3,T4,T6,T7 (OPEN excluded)
    assert btc["covered_trades"] == 4
    assert btc["uncovered_trades"] == 2  # T6 (entry 0), T7 (bad entry_time)
    # MFE: T1 3.0, T2 4.0, T3 1.0, T4 0.0 -> avg 2.0
    assert btc["avg_mfe_pct"] == pytest.approx(2.0)
    # MAE: T1 2.0, T2 3.0, T3 3.0, T4 2.0 -> avg 2.5
    assert btc["avg_mae_pct"] == pytest.approx(2.5)
    # Winners T1 (MFE 3.0), T4 (0.0) -> 1.5; losers T2 (4.0), T3 (1.0) -> 2.5
    assert btc["winners_avg_mfe_pct"] == pytest.approx(1.5)
    assert btc["losers_avg_mfe_pct"] == pytest.approx(2.5)

    eth = payload["by_symbol"]["ETHUSDT"]
    assert eth["closed_trades"] == 1
    assert eth["covered_trades"] == 0
    assert eth["uncovered_trades"] == 1
    assert eth["avg_mfe_pct"] is None
    assert eth["winners_avg_mfe_pct"] is None
    assert eth["losers_avg_mfe_pct"] is None
    assert eth["losers_reached_breakeven_pct"] is None

    overall = payload["overall"]
    assert overall["closed_trades"] == 7
    assert overall["covered_trades"] == 4
    assert overall["uncovered_trades"] == 3
    assert overall["avg_mfe_pct"] == pytest.approx(2.0)
    assert overall["avg_mae_pct"] == pytest.approx(2.5)
    assert payload["round_trip_cost_pct"] == pytest.approx(0.30)

    # Losers T2 (MFE 4.0) and T3 (MFE 1.0) both reached the 0.30% cost.
    assert overall["losers_reached_breakeven_count"] == 2
    assert overall["losers_reached_breakeven_pct"] == pytest.approx(100.0)

    json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)


def test_losers_reached_breakeven_custom_cost(tmp_path):
    db_path = _create_populated_db(tmp_path / "cost.db")

    payload = build_trade_excursion_from_db(db_path, round_trip_cost_pct=5.0)

    # No loser MFE (4.0, 1.0) reaches a 5.0% round-trip cost.
    assert payload["overall"]["losers_reached_breakeven_count"] == 0
    assert payload["overall"]["losers_reached_breakeven_pct"] == pytest.approx(0.0)
    assert payload["by_symbol"]["BTCUSDT"]["losers_reached_breakeven_count"] == 0


def test_since_exit_time_filtering(tmp_path):
    db_path = _create_populated_db(tmp_path / "since.db")

    payload = build_trade_excursion_from_db(
        db_path, since_exit_time="2026-12-15T10:03:00+00:00"
    )

    # Only T2 (exit 10:04), T4 (exit 10:05) and ETH T5 (2026-12-16) remain.
    btc = payload["by_symbol"]["BTCUSDT"]
    assert btc["closed_trades"] == 2
    assert btc["covered_trades"] == 2
    assert btc["uncovered_trades"] == 0
    assert btc["avg_mfe_pct"] == pytest.approx(2.0)  # (4.0 + 0.0) / 2
    assert btc["avg_mae_pct"] == pytest.approx(2.5)  # (3.0 + 2.0) / 2
    assert btc["winners_avg_mfe_pct"] == pytest.approx(0.0)
    assert btc["losers_avg_mfe_pct"] == pytest.approx(4.0)
    assert btc["losers_reached_breakeven_count"] == 1
    assert btc["losers_reached_breakeven_pct"] == pytest.approx(100.0)

    assert payload["by_symbol"]["ETHUSDT"]["uncovered_trades"] == 1
    assert payload["overall"]["closed_trades"] == 3


def test_empty_and_missing_tables(tmp_path):
    # No tables at all.
    bare = tmp_path / "bare.db"
    sqlite3.connect(str(bare)).close()
    payload = build_trade_excursion_from_db(bare)
    assert payload["overall"] == ZERO_SUMMARY
    assert payload["by_symbol"] == {}

    # Journal present, candles table missing -> everything uncovered.
    journal_only = tmp_path / "journal_only.db"
    conn = sqlite3.connect(str(journal_only))
    try:
        _create_schema(conn)
        conn.execute("DROP TABLE market_candles")
        _insert_trade(conn, "BTCUSDT", "LONG", 100.0, _ts(0), _ts(1), pnl=5.0)
        conn.commit()
    finally:
        conn.close()
    payload = build_trade_excursion_from_db(journal_only)
    assert payload["overall"]["closed_trades"] == 1
    assert payload["overall"]["covered_trades"] == 0
    assert payload["overall"]["uncovered_trades"] == 1
    assert payload["overall"]["avg_mfe_pct"] is None


def test_missing_db_and_invalid_inputs_rejected(tmp_path):
    with pytest.raises(FileNotFoundError):
        build_trade_excursion_from_db(tmp_path / "missing.db")

    db_path = _create_populated_db(tmp_path / "invalid.db")
    with pytest.raises(ValueError):
        build_trade_excursion_from_db(db_path, since_exit_time="not-a-timestamp")
    with pytest.raises(ValueError):
        build_trade_excursion_from_db(db_path, round_trip_cost_pct=-0.1)


def test_strict_read_only_guarantee(tmp_path):
    db_path = _create_populated_db(tmp_path / "readonly.db")
    before_hash = _file_sha256(db_path)
    before_mtime_ns = db_path.stat().st_mtime_ns

    payload = build_trade_excursion_from_db(db_path)
    assert payload["overall"]["covered_trades"] == 4

    assert _file_sha256(db_path) == before_hash
    assert db_path.stat().st_mtime_ns == before_mtime_ns
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db_path) + suffix).exists()


def test_markdown_format(tmp_path):
    db_path = _create_populated_db(tmp_path / "markdown.db")
    payload = build_trade_excursion_from_db(db_path)

    markdown = format_trade_excursion_markdown(payload, db_path=db_path)

    assert "Trade Excursion (MFE/MAE)" in markdown
    assert "overall" in markdown
    assert "BTCUSDT" in markdown
    assert "ETHUSDT" in markdown
    assert "Avg MFE %" in markdown
    assert "Losers reached BE" in markdown


def test_cli_main_markdown_and_json(tmp_path, capsys):
    db_path = _create_populated_db(tmp_path / "cli.db")

    assert main(["--db", str(db_path)]) == 0
    markdown = capsys.readouterr().out
    assert "Trade Excursion (MFE/MAE)" in markdown
    assert "BTCUSDT" in markdown
    assert "overall" in markdown

    assert (
        main(
            [
                "--db",
                str(db_path),
                "--since",
                "2026-12-15T10:03:00+00:00",
                "--cost-pct",
                "5.0",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["round_trip_cost_pct"] == pytest.approx(5.0)
    assert payload["overall"]["closed_trades"] == 3
    assert payload["overall"]["losers_reached_breakeven_count"] == 0


def test_cli_subprocess_module_entrypoint(tmp_path):
    db_path = _create_populated_db(tmp_path / "subprocess.db")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.analysis.trade_excursion",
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
    assert payload["overall"]["closed_trades"] == 7
    assert payload["overall"]["covered_trades"] == 4
    assert payload["by_symbol"]["BTCUSDT"]["avg_mfe_pct"] == pytest.approx(2.0)
    assert payload["by_symbol"]["ETHUSDT"]["uncovered_trades"] == 1
