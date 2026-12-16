"""Tests for the read-only Unified Operator Digest analyzer.

All tests use ``tmp_path`` synthetic databases matching the real
ATLAS schemas (``paper_account``, ``positions``, ``risk_state``,
``trade_journal``, ``execution_intents``/``pending_intents``,
``market_candles``); the production database is never touched.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from app.analysis.operator_digest import (
    build_operator_digest_from_db,
    format_operator_digest_markdown,
    main,
)

AS_OF = "2026-12-15T18:00:00+00:00"
ALL_CLEAR = (
    "All clear: positions are marked, risk is not halted, "
    "and no intents are stuck."
)

_SCHEMA = """
CREATE TABLE paper_account (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    cash REAL NOT NULL
);
CREATE TABLE positions (
    symbol TEXT PRIMARY KEY,
    trade_id TEXT,
    side TEXT NOT NULL,
    quantity REAL NOT NULL,
    entry_price REAL NOT NULL,
    entry_time TEXT NOT NULL,
    entry_fee REAL NOT NULL,
    stop_price REAL
);
CREATE TABLE risk_state (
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
CREATE TABLE trade_journal (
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
CREATE TABLE execution_intents (
    intent_id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE market_candles (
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
"""


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.executescript(_SCHEMA)
    conn.commit()
    return conn


def _healthy_db(tmp_path: Path, name: str = "healthy.db") -> Path:
    """Fresh-mark LONG+SHORT snapshot; see module-level expectations.

    as_of 18:00, timeframe 5m (default max age 300s):
    - BTCUSDT 5m candle open 17:54 close 110 -> age 60s (fresh)
    - ETHUSDT 5m candle open 17:54 close 90  -> age 60s (fresh)
    LONG BTC qty 2 entry 100 -> uPnL +20; SHORT ETH qty 3 entry 100
    -> uPnL +30 (unrealized total 50). PaperBroker mark-to-market
    equity = cash + LONG marks - SHORT marks
    = 10000 + 110*2 - 90*3 = 9950 (NOT cash + unrealized = 10050).
    risk: peak 10200, day_start 10000, realized -50 (-0.005),
    daily headroom 0.03 - 0.005 = 0.025, drawdown 250/10200.
    """
    path = tmp_path / name
    conn = _connect(path)
    try:
        conn.execute("INSERT INTO paper_account (id, cash) VALUES (1, 10000.0)")
        conn.execute(
            "INSERT INTO risk_state (id, equity_peak, day_start_equity,"
            " realized_daily_pnl, concurrent_positions, halted, halt_reason)"
            " VALUES (1, 10200.0, 10000.0, -50.0, 2, 0, NULL)"
        )
        conn.executemany(
            "INSERT INTO positions (symbol, trade_id, side, quantity,"
            " entry_price, entry_time, entry_fee, stop_price)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("ETHUSDT", "t-eth", "SHORT", 3.0, 100.0,
                 "2026-12-15T17:00:00+00:00", 0.3, 105.0),
                ("BTCUSDT", "t-btc", "LONG", 2.0, 100.0,
                 "2026-12-15T16:00:00+00:00", 0.2, 95.0),
            ],
        )
        conn.executemany(
            "INSERT INTO market_candles (symbol, timeframe, open, high, low,"
            " close, volume, timestamp) VALUES (?, '5m', ?, ?, ?, ?, ?, ?)",
            [
                ("BTCUSDT", 108.0, 111.0, 107.0, 110.0, 12.0,
                 "2026-12-15T17:54:00+00:00"),
                ("ETHUSDT", 92.0, 93.0, 89.0, 90.0, 20.0,
                 "2026-12-15T17:54:00+00:00"),
            ],
        )
        conn.executemany(
            "INSERT INTO execution_intents (intent_id, symbol, status, created_at)"
            " VALUES (?, ?, ?, '2026-12-15T17:00:00+00:00')",
            [
                ("i1", "BTCUSDT", "EXECUTED"),
                ("i2", "ETHUSDT", "EXECUTED"),
                ("i3", "BTCUSDT", "FAILED"),
                ("i4", "SOLUSDT", "EXPIRED"),
            ],
        )
        conn.executemany(
            "INSERT INTO trade_journal (symbol, side, quantity, entry_price,"
            " exit_price, entry_time, exit_time, pnl, fee, status, exit_reason)"
            " VALUES (?, ?, 1.0, 100.0, 100.0, '2026-12-15T09:00:00+00:00',"
            " ?, ?, ?, ?, ?)",
            [
                ("BTCUSDT", "LONG", "2026-12-15T10:00:00+00:00",
                 100.0, 2.0, "CLOSED", "take profit"),
                ("ETHUSDT", "SHORT", "2026-12-15T16:00:00+00:00",
                 -40.0, 1.0, "CLOSED", "stop loss"),
                ("BTCUSDT", "LONG", "2026-12-15T17:40:00+00:00",
                 -30.0, 1.5, "CLOSED", "stop_loss"),
                ("SOLUSDT", "LONG", "2026-12-15T18:30:00+00:00",
                 60.0, 2.0, "CLOSED", "strategy reversal"),
                ("XRPUSDT", "SHORT", "2026-12-15T19:00:00+00:00",
                 10.0, 0.5, "CLOSED", "take profit"),
                ("DOGEUSDT", "LONG", "not-a-timestamp",
                 5.0, 0.5, "CLOSED", "take profit"),
                ("BTCUSDT", "LONG", "2026-12-15T19:30:00+00:00",
                 999.0, 9.0, "OPEN", "take profit"),
            ],
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _mutate(path: Path, sql: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _assert_strict_json_safe(value, path: str = "$") -> None:
    if isinstance(value, float):
        assert math.isfinite(value), f"non-finite float at {path}: {value!r}"
    elif isinstance(value, dict):
        for key, item in value.items():
            _assert_strict_json_safe(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _assert_strict_json_safe(item, f"{path}[{index}]")


def test_healthy_snapshot_exact_accounting(tmp_path):
    path = _healthy_db(tmp_path)
    payload = build_operator_digest_from_db(path, as_of=AS_OF)

    health = payload["health_summary"]
    assert health["status"] == "HEALTHY"
    assert health["issues"] == []
    assert health["as_of"] == AS_OF
    assert health["timeframe"] == "5m"
    assert health["max_mark_age_seconds"] == 300
    assert payload["operator_alerts"] == [ALL_CLEAR]

    account = payload["account_and_risk"]
    assert account["cash"] == pytest.approx(10000.0)
    assert account["unrealized_pnl"] == pytest.approx(50.0)
    assert account["equity"] == pytest.approx(10000.0 + 110.0 * 2 - 90.0 * 3)
    assert account["equity_peak"] == pytest.approx(10200.0)
    assert account["day_start_equity"] == pytest.approx(10000.0)
    assert account["realized_daily_pnl"] == pytest.approx(-50.0)
    assert account["realized_daily_pnl_pct"] == pytest.approx(-0.005)
    assert account["daily_loss_headroom_pct"] == pytest.approx(0.025)
    expected_drawdown = 250.0 / 10200.0
    assert account["drawdown_pct"] == pytest.approx(expected_drawdown)
    assert account["drawdown_headroom_pct"] == pytest.approx(0.10 - expected_drawdown)
    assert account["halted"] is False
    assert account["open_positions_count"] == 2
    assert account["max_concurrent_positions"] == 3

    positions = payload["open_positions"]
    assert [p["symbol"] for p in positions] == ["BTCUSDT", "ETHUSDT"]
    btc, eth = positions
    assert btc["side"] == "LONG"
    assert btc["quantity"] == pytest.approx(2.0)
    assert btc["entry_price"] == pytest.approx(100.0)
    assert btc["stop_price"] == pytest.approx(95.0)
    assert btc["mark_price"] == pytest.approx(110.0)
    assert btc["mark_age_seconds"] == pytest.approx(60.0)
    assert btc["unrealized_pnl"] == pytest.approx(20.0)
    assert btc["notional"] == pytest.approx(200.0)
    assert btc["trade_id"] == "t-btc"
    assert eth["side"] == "SHORT"
    assert eth["mark_price"] == pytest.approx(90.0)
    assert eth["unrealized_pnl"] == pytest.approx(30.0)
    assert eth["notional"] == pytest.approx(300.0)
    assert eth["trade_id"] == "t-eth"

    assert payload["intent_summary"] == {
        "pending": 0,
        "executing": 0,
        "executed": 2,
        "failed": 1,
        "expired": 1,
        "total": 4,
    }

    json.dumps(payload, sort_keys=True, allow_nan=False)
    _assert_strict_json_safe(payload)


def test_short_only_account_equity_matches_paper_broker(tmp_path):
    """Regression: SHORT equity is cash - mark*qty, not cash + uPnL.

    Broker opened a SHORT of 4 @ 100 from 10000 starting cash, so
    persisted cash already includes the 400 short proceeds (10400).
    At mark 110: uPnL = -40 and correct equity = 10400 - 440 = 9960.
    The buggy cash + unrealized formula would report 10360.
    """
    path = tmp_path / "short-only.db"
    conn = _connect(path)
    try:
        conn.execute("INSERT INTO paper_account (id, cash) VALUES (1, 10400.0)")
        conn.execute(
            "INSERT INTO risk_state (id, equity_peak, day_start_equity,"
            " realized_daily_pnl, concurrent_positions, halted, halt_reason)"
            " VALUES (1, 10000.0, 10000.0, 0.0, 1, 0, NULL)"
        )
        conn.execute(
            "INSERT INTO positions (symbol, trade_id, side, quantity,"
            " entry_price, entry_time, entry_fee, stop_price)"
            " VALUES ('ETHUSDT', 't-short', 'SHORT', 4.0, 100.0,"
            " '2026-12-15T17:00:00+00:00', 0.4, 105.0)"
        )
        conn.execute(
            "INSERT INTO market_candles (symbol, timeframe, open, high, low,"
            " close, volume, timestamp)"
            " VALUES ('ETHUSDT', '5m', 108.0, 111.0, 107.0, 110.0, 5.0,"
            " '2026-12-15T17:54:00+00:00')"
        )
        conn.commit()
    finally:
        conn.close()

    payload = build_operator_digest_from_db(path, as_of=AS_OF)
    account = payload["account_and_risk"]
    assert payload["open_positions"][0]["unrealized_pnl"] == pytest.approx(-40.0)
    assert account["unrealized_pnl"] == pytest.approx(-40.0)
    assert account["cash"] == pytest.approx(10400.0)
    assert account["equity"] == pytest.approx(10400.0 - 110.0 * 4)
    assert account["equity"] != pytest.approx(10400.0 - 40.0)  # old buggy value
    assert account["drawdown_pct"] == pytest.approx(40.0 / 10000.0)
    assert account["drawdown_headroom_pct"] == pytest.approx(0.10 - 40.0 / 10000.0)
    assert payload["health_summary"]["status"] == "HEALTHY"

    # Mark falls to 90 (short in profit): equity = 10400 - 360 = 10040,
    # above the 10000 peak, so drawdown floors at 0.0.
    _mutate(path, "UPDATE market_candles SET close = 90.0 WHERE symbol = 'ETHUSDT'")
    payload = build_operator_digest_from_db(path, as_of=AS_OF)
    account = payload["account_and_risk"]
    assert account["unrealized_pnl"] == pytest.approx(40.0)
    assert account["equity"] == pytest.approx(10400.0 - 90.0 * 4)
    assert account["equity"] != pytest.approx(10400.0 + 40.0)  # old buggy value
    assert account["drawdown_pct"] == pytest.approx(0.0)
    assert account["drawdown_headroom_pct"] == pytest.approx(0.10)


def test_phase_performance_overall_vs_since_boundary(tmp_path):
    path = _healthy_db(tmp_path)
    payload = build_operator_digest_from_db(path, as_of=AS_OF)
    phases = payload["phase_performance"]

    overall = phases["overall"]
    assert overall["trades"] == 6  # OPEN row excluded, unparseable included
    assert overall["wins"] == 4
    assert overall["losses"] == 2
    assert overall["win_rate"] == pytest.approx(4 / 6)
    assert overall["net_pnl"] == pytest.approx(105.0)
    assert overall["total_fees"] == pytest.approx(7.5)
    assert overall["gross_pnl"] == pytest.approx(112.5)
    assert overall["avg_pnl"] == pytest.approx(17.5)
    assert overall["stop_loss_count"] == 2

    since = phases["since_boundary"]  # >= 2026-12-15T17:40:00+00:00 (equality counts)
    assert since["trades"] == 3
    assert since["wins"] == 2
    assert since["losses"] == 1
    assert since["win_rate"] == pytest.approx(2 / 3)
    assert since["net_pnl"] == pytest.approx(40.0)
    assert since["total_fees"] == pytest.approx(4.0)
    assert since["gross_pnl"] == pytest.approx(44.0)
    assert since["avg_pnl"] == pytest.approx(40.0 / 3)
    assert since["stop_loss_count"] == 1


def test_recent_closed_trades_ordering_and_limit(tmp_path):
    path = _healthy_db(tmp_path)
    payload = build_operator_digest_from_db(path, as_of=AS_OF)
    recent = payload["recent_closed_trades"]
    assert [t["symbol"] for t in recent] == [
        "XRPUSDT", "SOLUSDT", "BTCUSDT", "ETHUSDT", "BTCUSDT",
    ]
    assert recent[0]["pnl"] == pytest.approx(10.0)
    assert recent[0]["fee"] == pytest.approx(0.5)
    assert recent[0]["exit_reason"] == "take profit"
    assert recent[0]["exit_time"] == "2026-12-15T19:00:00+00:00"
    # Unparseable and OPEN rows never appear.
    assert all(t["exit_time"] != "not-a-timestamp" for t in recent)

    limited = build_operator_digest_from_db(
        path, as_of=AS_OF, recent_trades_limit=2
    )["recent_closed_trades"]
    assert [t["symbol"] for t in limited] == ["XRPUSDT", "SOLUSDT"]


def test_stale_mark_quote_fails_closed(tmp_path):
    path = _healthy_db(tmp_path)
    _mutate(
        path,
        "UPDATE market_candles SET timestamp = '2026-12-15T17:40:00+00:00'"
        " WHERE symbol = 'BTCUSDT'",
    )  # close 17:45 -> age 900s > 300s
    payload = build_operator_digest_from_db(path, as_of=AS_OF)

    health = payload["health_summary"]
    assert health["status"] == "UNHEALTHY"
    assert any(
        "stale mark quote for BTCUSDT: age=900s exceeds limit=300s" in issue
        for issue in health["issues"]
    )
    btc = payload["open_positions"][0]
    assert btc["symbol"] == "BTCUSDT"
    assert btc["mark_price"] is None
    assert btc["mark_age_seconds"] == pytest.approx(900.0)
    assert btc["unrealized_pnl"] is None
    assert payload["account_and_risk"]["unrealized_pnl"] is None
    assert payload["account_and_risk"]["equity"] is None
    assert payload["account_and_risk"]["drawdown_pct"] is None
    assert any("Stale mark quote for BTCUSDT" in a for a in payload["operator_alerts"])

    # A wider explicit max-age makes the same quote fresh again.
    relaxed = build_operator_digest_from_db(
        path, as_of=AS_OF, max_mark_age_seconds=1000
    )
    assert relaxed["health_summary"]["status"] == "HEALTHY"
    assert relaxed["account_and_risk"]["equity"] == pytest.approx(9950.0)


def test_missing_mark_quote_fails_closed(tmp_path):
    path = _healthy_db(tmp_path)
    _mutate(path, "DELETE FROM market_candles WHERE symbol = 'ETHUSDT'")
    payload = build_operator_digest_from_db(path, as_of=AS_OF)

    assert payload["health_summary"]["status"] == "UNHEALTHY"
    assert any(
        "no mark quote available for ETHUSDT" in i
        for i in payload["health_summary"]["issues"]
    )
    eth = payload["open_positions"][1]
    assert eth["symbol"] == "ETHUSDT"
    assert eth["mark_price"] is None
    assert eth["mark_age_seconds"] is None
    assert eth["unrealized_pnl"] is None
    assert eth["notional"] == pytest.approx(300.0)
    assert payload["account_and_risk"]["unrealized_pnl"] is None
    assert payload["account_and_risk"]["equity"] is None


def test_halted_risk_state_fails_closed(tmp_path):
    path = _healthy_db(tmp_path)
    _mutate(
        path,
        "UPDATE risk_state SET halted = 1, halt_reason = 'daily loss limit breached'",
    )
    payload = build_operator_digest_from_db(path, as_of=AS_OF)

    assert payload["health_summary"]["status"] == "UNHEALTHY"
    assert any(
        "risk manager halted: daily loss limit breached" in i
        for i in payload["health_summary"]["issues"]
    )
    assert payload["account_and_risk"]["halted"] is True
    assert any("Risk manager halted" in a for a in payload["operator_alerts"])


def test_executing_intents_fail_closed_and_pending_alerts(tmp_path):
    path = _healthy_db(tmp_path)
    _mutate(
        path,
        "INSERT INTO execution_intents (intent_id, symbol, status, created_at)"
        " VALUES ('i9', 'BTCUSDT', 'executing', '2026-12-15T17:59:00+00:00')",
    )
    _mutate(
        path,
        "INSERT INTO execution_intents (intent_id, symbol, status, created_at)"
        " VALUES ('i10', 'ETHUSDT', 'PENDING', '2026-12-15T17:59:30+00:00')",
    )
    payload = build_operator_digest_from_db(path, as_of=AS_OF)

    assert payload["health_summary"]["status"] == "UNHEALTHY"
    assert any(
        "1 EXECUTING intent(s) require reconciliation" in i
        for i in payload["health_summary"]["issues"]
    )
    summary = payload["intent_summary"]
    assert summary["executing"] == 1  # lowercase status normalized
    assert summary["pending"] == 1
    assert summary["total"] == 6
    assert any("EXECUTING" in a for a in payload["operator_alerts"])
    assert any("PENDING" in a for a in payload["operator_alerts"])


def test_daily_loss_headroom_alert_and_positive_pnl_branch(tmp_path):
    path = _healthy_db(tmp_path)
    _mutate(path, "UPDATE risk_state SET realized_daily_pnl = -260.0")
    payload = build_operator_digest_from_db(path, as_of=AS_OF)
    account = payload["account_and_risk"]
    assert account["realized_daily_pnl_pct"] == pytest.approx(-0.026)
    assert account["daily_loss_headroom_pct"] == pytest.approx(0.004)
    assert any("Daily loss headroom low" in a for a in payload["operator_alerts"])

    _mutate(path, "UPDATE risk_state SET realized_daily_pnl = 100.0")
    payload = build_operator_digest_from_db(path, as_of=AS_OF)
    account = payload["account_and_risk"]
    assert account["realized_daily_pnl_pct"] == pytest.approx(0.01)
    # Positive daily PnL does not add headroom beyond the limit itself.
    assert account["daily_loss_headroom_pct"] == pytest.approx(0.03)
    assert not any("Daily loss headroom low" in a for a in payload["operator_alerts"])


def test_timeframe_default_max_mark_age_and_exact_timeframe_marks(tmp_path):
    path = _healthy_db(tmp_path)
    one_minute = build_operator_digest_from_db(path, timeframe="1m", as_of=AS_OF)
    assert one_minute["health_summary"]["max_mark_age_seconds"] == 60
    # Only 5m candles exist; marks are looked up on the exact timeframe.
    assert one_minute["health_summary"]["status"] == "UNHEALTHY"
    assert all(p["mark_price"] is None for p in one_minute["open_positions"])

    hourly = build_operator_digest_from_db(path, timeframe="1h", as_of=AS_OF)
    assert hourly["health_summary"]["max_mark_age_seconds"] == 3600


def test_pending_intents_table_fallback(tmp_path):
    path = tmp_path / "pending-fallback.db"
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            CREATE TABLE pending_intents (
                intent_id TEXT PRIMARY KEY, symbol TEXT NOT NULL,
                side TEXT NOT NULL, decision_timestamp TEXT NOT NULL,
                source_candle_timestamp TEXT NOT NULL, status TEXT NOT NULL,
                atr REAL, created_at TEXT NOT NULL, executed_at TEXT,
                trade_id TEXT, reason TEXT
            );
            """
        )
        conn.executemany(
            "INSERT INTO pending_intents (intent_id, symbol, side,"
            " decision_timestamp, source_candle_timestamp, status, created_at)"
            " VALUES (?, 'BTCUSDT', 'LONG', '2026-12-15T17:00:00+00:00',"
            " '2026-12-15T17:00:00+00:00', ?, '2026-12-15T17:00:00+00:00')",
            [("p1", "PENDING"), ("p2", "EXECUTED"), ("p3", "CANCELLED")],
        )
        conn.commit()
    finally:
        conn.close()

    payload = build_operator_digest_from_db(path, as_of=AS_OF)
    summary = payload["intent_summary"]
    assert summary["pending"] == 1
    assert summary["executed"] == 1
    # CANCELLED counts toward total but has no dedicated bucket.
    assert summary["total"] == 3


def test_bare_and_empty_tables_return_zeroed_structures(tmp_path):
    bare = tmp_path / "bare.db"
    conn = sqlite3.connect(str(bare))  # valid SQLite file, no tables
    conn.close()

    for candidate in (bare,):
        payload = build_operator_digest_from_db(candidate, as_of=AS_OF)
        health = payload["health_summary"]
        assert health["status"] == "HEALTHY"
        assert health["issues"] == []
        account = payload["account_and_risk"]
        assert account["cash"] == 0.0
        assert account["unrealized_pnl"] == 0.0
        assert account["equity"] == 0.0
        assert account["equity_peak"] == 0.0
        assert account["day_start_equity"] == 0.0
        assert account["realized_daily_pnl"] == 0.0
        assert account["realized_daily_pnl_pct"] == 0.0
        assert account["daily_loss_headroom_pct"] == pytest.approx(0.03)
        assert account["drawdown_pct"] is None
        assert account["drawdown_headroom_pct"] is None
        assert account["halted"] is False
        assert account["open_positions_count"] == 0
        assert payload["open_positions"] == []
        assert payload["intent_summary"] == {
            "pending": 0, "executing": 0, "executed": 0,
            "failed": 0, "expired": 0, "total": 0,
        }
        zero_phase = {
            "trades": 0, "wins": 0, "losses": 0, "win_rate": 0.0,
            "net_pnl": 0.0, "total_fees": 0.0, "gross_pnl": 0.0,
            "avg_pnl": 0.0, "stop_loss_count": 0,
        }
        assert payload["phase_performance"]["overall"] == zero_phase
        assert payload["phase_performance"]["since_boundary"] == zero_phase
        assert payload["recent_closed_trades"] == []
        assert payload["operator_alerts"] == [ALL_CLEAR]
        json.dumps(payload, sort_keys=True, allow_nan=False)

    empty = tmp_path / "empty-tables.db"
    conn = _connect(empty)
    conn.close()
    payload = build_operator_digest_from_db(empty, as_of=AS_OF)
    assert payload["health_summary"]["status"] == "HEALTHY"
    assert payload["account_and_risk"]["cash"] == 0.0
    assert payload["phase_performance"]["overall"]["trades"] == 0


def test_missing_db_and_invalid_inputs_rejected(tmp_path):
    path = _healthy_db(tmp_path)
    with pytest.raises(FileNotFoundError):
        build_operator_digest_from_db(tmp_path / "absent.db", as_of=AS_OF)

    invalid_kwargs = [
        {"timeframe": "2m"},
        {"timeframe": ""},
        {"timeframe": None},
        {"timeframe": 5},
        {"max_concurrent_positions": 0},
        {"max_concurrent_positions": -1},
        {"max_concurrent_positions": True},
        {"max_concurrent_positions": "3"},
        {"daily_loss_limit_pct": 0.0},
        {"daily_loss_limit_pct": -0.01},
        {"daily_loss_limit_pct": float("nan")},
        {"daily_loss_limit_pct": float("inf")},
        {"max_drawdown_pct": 0.0},
        {"max_drawdown_pct": -0.1},
        {"max_drawdown_pct": float("nan")},
        {"max_drawdown_pct": float("-inf")},
        {"max_mark_age_seconds": 0},
        {"max_mark_age_seconds": -60},
        {"max_mark_age_seconds": True},
        {"since_exit_time": "not-a-timestamp"},
        {"since_exit_time": ""},
        {"since_exit_time": 12345},
        {"as_of": "not-a-timestamp"},
        {"as_of": ""},
        {"recent_trades_limit": 0},
        {"recent_trades_limit": -2},
        {"recent_trades_limit": False},
    ]
    for kwargs in invalid_kwargs:
        params: dict = {"as_of": AS_OF}
        params.update(kwargs)
        with pytest.raises(ValueError):
            build_operator_digest_from_db(path, **params)


def test_non_finite_values_are_json_safe(tmp_path):
    path = _healthy_db(tmp_path)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("UPDATE paper_account SET cash = ?", (float("inf"),))
        conn.execute(
            "UPDATE risk_state SET realized_daily_pnl = ?, equity_peak = ?",
            (float("-inf"), float("inf")),
        )
        conn.execute(
            "UPDATE market_candles SET close = ? WHERE symbol = 'BTCUSDT'",
            (float("inf"),),
        )
        conn.execute(
            "UPDATE trade_journal SET pnl = ? WHERE symbol = 'SOLUSDT'",
            (float("-inf"),),
        )
        conn.commit()
    finally:
        conn.close()

    payload = build_operator_digest_from_db(path, as_of=AS_OF)
    text = json.dumps(payload, sort_keys=True, allow_nan=False)
    reparsed = json.loads(text)
    assert reparsed["health_summary"]["status"] == "UNHEALTHY"  # BTC mark invalid
    _assert_strict_json_safe(payload)
    assert payload["account_and_risk"]["cash"] == 0.0


def test_strict_read_only_invariant(tmp_path):
    path = _healthy_db(tmp_path)
    before_bytes = path.read_bytes()
    before_hash = hashlib.sha256(before_bytes).hexdigest()
    before_mtime = path.stat().st_mtime_ns

    build_operator_digest_from_db(path, as_of=AS_OF)
    build_operator_digest_from_db(path, as_of=AS_OF, timeframe="1h")
    main(["--db", str(path), "--as-of", AS_OF, "--json"])  # also via CLI path

    assert hashlib.sha256(path.read_bytes()).hexdigest() == before_hash
    assert path.stat().st_mtime_ns == before_mtime
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(path) + suffix).exists(), f"sidecar created: {suffix}"


def test_markdown_format_sections(tmp_path):
    path = _healthy_db(tmp_path)
    payload = build_operator_digest_from_db(path, as_of=AS_OF)
    markdown = format_operator_digest_markdown(payload, db_path=path)
    assert markdown.startswith("# ATLAS Operator Digest")
    for heading in (
        "## Health Summary",
        "## Account & Risk",
        "## Open Positions",
        "## Intent Summary",
        "## Phase Performance",
        "## Recent Closed Trades",
        "## Operator Alerts",
    ):
        assert heading in markdown
    assert "HEALTHY" in markdown
    assert "BTCUSDT" in markdown
    assert ALL_CLEAR in markdown

    _mutate(path, "DELETE FROM market_candles WHERE symbol = 'BTCUSDT'")
    degraded = build_operator_digest_from_db(path, as_of=AS_OF)
    degraded_md = format_operator_digest_markdown(degraded, db_path=path)
    assert "UNHEALTHY" in degraded_md
    assert "n/a" in degraded_md


def test_cli_main_markdown_and_json(capsys, tmp_path):
    path = _healthy_db(tmp_path)

    assert main(["--db", str(path), "--as-of", AS_OF]) == 0
    markdown_out = capsys.readouterr().out
    assert "# ATLAS Operator Digest" in markdown_out
    assert "HEALTHY" in markdown_out

    assert main(["--db", str(path), "--as-of", AS_OF, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["health_summary"]["status"] == "HEALTHY"
    assert payload["account_and_risk"]["equity"] == pytest.approx(9950.0)

    assert main([
        "--db", str(path), "--as-of", AS_OF, "--json",
        "--timeframe", "1m", "--max-concurrent-positions", "7",
        "--daily-loss-limit-pct", "0.05", "--max-drawdown-pct", "0.2",
        "--max-mark-age", "45", "--since", "2026-12-15T00:00:00+00:00",
        "--recent-limit", "2",
    ]) == 0
    custom = json.loads(capsys.readouterr().out)
    assert custom["timeframe"] == "1m"
    assert custom["health_summary"]["max_mark_age_seconds"] == 45
    assert custom["account_and_risk"]["max_concurrent_positions"] == 7
    assert custom["account_and_risk"]["daily_loss_headroom_pct"] == pytest.approx(0.045)
    assert len(custom["recent_closed_trades"]) == 2


def test_cli_subprocess_module_entrypoint(tmp_path):
    path = _healthy_db(tmp_path)
    root = Path(__file__).resolve().parents[1]

    markdown_run = subprocess.run(
        [sys.executable, "-m", "app.analysis.operator_digest",
         "--db", str(path), "--as-of", AS_OF],
        cwd=str(root), capture_output=True, text=True, timeout=120,
    )
    assert markdown_run.returncode == 0, markdown_run.stderr
    assert "# ATLAS Operator Digest" in markdown_run.stdout
    assert "HEALTHY" in markdown_run.stdout

    json_run = subprocess.run(
        [sys.executable, "-m", "app.analysis.operator_digest",
         "--db", str(path), "--as-of", AS_OF, "--json"],
        cwd=str(root), capture_output=True, text=True, timeout=120,
    )
    assert json_run.returncode == 0, json_run.stderr
    payload = json.loads(json_run.stdout)
    assert payload["health_summary"]["status"] == "HEALTHY"
    assert payload["phase_performance"]["overall"]["trades"] == 6
    assert payload["intent_summary"]["total"] == 4
