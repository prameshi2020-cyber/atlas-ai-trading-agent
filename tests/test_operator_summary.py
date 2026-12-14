import sqlite3
from pathlib import Path

import pytest

from app.analysis.operator_summary import build_journal_summary_from_db


def _insert_row(conn: sqlite3.Connection, table: str, row_values: dict[str, object]) -> None:
    cols = conn.execute(f"PRAGMA table_info({table})").fetchall()
    # col tuple: (cid, name, type, notnull, dflt_value, pk)
    payload: dict[str, object] = {}
    for _, name, col_type, notnull, dflt_value, pk in cols:
        if pk == 1:
            continue
        if name in row_values:
            payload[name] = row_values[name]
        elif notnull and dflt_value is None:
            t = (col_type or "").upper()
            if "INT" in t:
                payload[name] = 1
            elif "REAL" in t or "FLOA" in t or "DOUB" in t or "NUM" in t:
                payload[name] = 1.0
            else:
                payload[name] = "2026-12-14T20:00:00+00:00"

    col_names = ", ".join(payload.keys())
    placeholders = ", ".join("?" for _ in payload)
    conn.execute(
        f"INSERT INTO {table} ({col_names}) VALUES ({placeholders})",
        list(payload.values()),
    )


def test_build_journal_summary_from_temp_db(tmp_path: Path):
    db_file = tmp_path / "test_atlas.db"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS trade_journal (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT,
            side TEXT,
            quantity REAL,
            entry_price REAL,
            exit_price REAL,
            fee REAL,
            pnl REAL,
            status TEXT
        );
        CREATE TABLE IF NOT EXISTS risk_state (
            id INTEGER PRIMARY KEY,
            current_day TEXT,
            halted INTEGER,
            halt_reason TEXT,
            realized_daily_pnl REAL
        );
        CREATE TABLE IF NOT EXISTS positions (
            symbol TEXT PRIMARY KEY,
            side TEXT
        );
        CREATE TABLE IF NOT EXISTS pending_intents (
            id INTEGER PRIMARY KEY,
            status TEXT
        );
        DELETE FROM trade_journal;
        DELETE FROM risk_state;
        DELETE FROM positions;
        DELETE FROM pending_intents;
        """
    )
    _insert_row(
        conn,
        "risk_state",
        {
            "id": 1,
            "current_day": "2026-12-14",
            "halted": 1,
            "halt_reason": "daily loss limit exceeded",
            "realized_daily_pnl": 16.0,
        },
    )
    _insert_row(conn, "positions", {"symbol": "ETHUSDT", "side": "SHORT", "quantity": 1.0})
    _insert_row(
        conn,
        "pending_intents",
        {
            "symbol": "ETHUSDT",
            "source_candle_timestamp": "2026-12-14T20:00:00+00:00",
            "status": "PENDING",
        },
    )
    _insert_row(
        conn,
        "pending_intents",
        {
            "symbol": "BTCUSDT",
            "source_candle_timestamp": "2026-12-14T20:05:00+00:00",
            "status": "EXECUTED",
        },
    )
    _insert_row(
        conn,
        "trade_journal",
        {
            "symbol": "ETHUSDT",
            "side": "SHORT",
            "quantity": 2.0,
            "entry_price": 1500.0,
            "exit_price": 1480.0,
            "fee": 2.0,
            "pnl": 38.0,
            "status": "CLOSED",
        },
    )
    _insert_row(
        conn,
        "trade_journal",
        {
            "symbol": "BTCUSDT",
            "side": "LONG",
            "quantity": 0.1,
            "entry_price": 45000.0,
            "exit_price": 44800.0,
            "fee": 2.0,
            "pnl": -22.0,
            "status": "CLOSED",
        },
    )
    conn.commit()
    conn.close()

    summary = build_journal_summary_from_db(db_file, slippage_bps=5.0, initial_equity=10000.0)
    assert summary["closed_trades"] == 2
    assert summary["profit_factor"] == pytest.approx(38.0 / 22.0)
    assert summary["payoff_ratio"] == pytest.approx(38.0 / 22.0)
    assert summary["open_positions_count"] == 1
    assert summary["intents_by_status"] == {"EXECUTED": 1, "PENDING": 1}
    assert len(summary["breakeven_scenarios"]) == 6


def test_missing_db_raises(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        build_journal_summary_from_db(tmp_path / "missing.db")
