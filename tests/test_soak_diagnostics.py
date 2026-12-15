import hashlib
import json
import math
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.analysis.soak_diagnostics import (
    _json_safe,
    build_soak_diagnostics_from_db,
    main,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASE_TIME = datetime(2026, 12, 15, tzinfo=timezone.utc)

EXPECTED_TOP_LEVEL_KEYS = {
    "db_path",
    "since_exit_time",
    "initial_equity",
    "rolling_window",
    "highlights",
    "journal_summary",
    "summary",
    "trade_breakdown",
    "symbol_breakdown",
    "intent_audit",
    "friction_breakeven",
    "trade_excursion",
    "regime_audit",
    "execution_quality",
    "equity_curve",
}

EXPECTED_SECTION_KEYS = {
    "journal_summary": {
        "closed_trades",
        "expectancy",
        "profit_factor",
        "payoff_ratio",
        "friction",
        "drawdown",
        "breakeven_scenarios",
        "risk_state",
        "open_positions_count",
        "intents_by_status",
    },
    "trade_breakdown": {"by_symbol", "by_side", "by_exit_reason"},
    "intent_audit": {
        "total_intents",
        "by_status",
        "by_symbol",
        "rejection_reasons",
        "execution_latency_seconds",
    },
    "friction_breakeven": {
        "db_path",
        "fee_rate",
        "slippage_bps",
        "atr_period",
        "configured_round_trip_breakeven_pct",
        "realized_journal_friction",
        "volatility_vs_friction",
    },
    "trade_excursion": {
        "db_path",
        "since_exit_time",
        "round_trip_cost_pct",
        "overall",
        "by_symbol",
    },
    "regime_audit": {
        "db_path",
        "since_exit_time",
        "atr_period",
        "atr_pct_tertiles",
        "by_session",
        "by_volatility_regime",
    },
    "execution_quality": {
        "db_path",
        "since_exit_time",
        "fee_rate_consistency",
        "candle_fill_slippage",
        "exit_reason_quality",
    },
    "equity_curve": {
        "db_path",
        "initial_equity",
        "rolling_window",
        "since_exit_time",
        "curve",
        "drawdown_episodes",
        "rolling",
        "summary",
    },
}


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
        """
    )


def _insert_candles(conn, symbol, *, step, half_range, candles=300, leg=30):
    price = 100.0
    for i in range(candles):
        direction = step if (i // leg) % 2 == 0 else -step
        open_ = price
        close = price + direction
        ts = BASE_TIME + timedelta(minutes=i)
        conn.execute(
            """
            INSERT INTO market_candles (
                symbol, timeframe, open, high, low, close, volume, timestamp
            ) VALUES (?, '1m', ?, ?, ?, ?, 10.0, ?)
            """,
            (
                symbol,
                open_,
                max(open_, close) + half_range,
                min(open_, close) - half_range,
                close,
                ts.isoformat(),
            ),
        )
        price = close


def _insert_trade(conn, trade_id, symbol, side, quantity, entry_price, exit_price,
                  entry_time, exit_time, pnl, fee, exit_reason):
    conn.execute(
        """
        INSERT INTO trade_journal (
            trade_id, symbol, side, quantity, entry_price, exit_price,
            entry_time, exit_time, pnl, fee, status, exit_reason
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CLOSED', ?)
        """,
        (trade_id, symbol, side, quantity, entry_price, exit_price,
         entry_time, exit_time, pnl, fee, exit_reason),
    )


def _insert_intent(conn, intent_id, symbol, status, created_at, executed_at=None, reason=None):
    conn.execute(
        """
        INSERT INTO pending_intents (
            intent_id, symbol, side, decision_timestamp,
            source_candle_timestamp, status, atr, created_at,
            executed_at, trade_id, reason
        ) VALUES (?, ?, 'LONG', ?, ?, ?, 1.5, ?, ?, NULL, ?)
        """,
        (intent_id, symbol, created_at, created_at, status, created_at, executed_at, reason),
    )


def _create_populated_db(path: Path) -> Path:
    conn = sqlite3.connect(str(path))
    try:
        _create_schema(conn)
        _insert_candles(conn, "BTCUSDT", step=0.5, half_range=0.5)
        _insert_candles(conn, "ETHUSDT", step=3.0, half_range=2.0)

        # t1..t5 (all CLOSED): pnls +50,-20,+10,-30,0 ; fees 1,1,1,0.5,1.
        _insert_trade(conn, "t1", "BTCUSDT", "LONG", 10.0, 100.0, 101.0,
                      "2026-12-15T00:20:00+00:00", "2026-12-15T00:40:00+00:00",
                      50.0, 1.0, "take_profit")
        _insert_trade(conn, "t2", "BTCUSDT", "LONG", 10.0, 100.0, 99.0,
                      "2026-12-15T01:20:00+00:00", "2026-12-15T01:40:00+00:00",
                      -20.0, 1.0, "stop_loss")
        _insert_trade(conn, "t3", "BTCUSDT", "SHORT", 10.0, 100.0, 99.0,
                      "2026-12-15T08:20:00+00:00", "2026-12-15T08:40:00+00:00",
                      10.0, 1.0, "take_profit")
        _insert_trade(conn, "t4", "ETHUSDT", "LONG", 2.0, 100.0, 98.0,
                      "2026-12-15T16:20:00+00:00", "2026-12-15T16:40:00+00:00",
                      -30.0, 0.5, "stop_loss")
        _insert_trade(conn, "t5", "BTCUSDT", "LONG", 10.0, 100.0, 100.0,
                      "2026-12-15T02:20:00+00:00", "2026-12-15T02:40:00+00:00",
                      0.0, 1.0, "timeout")

        _insert_intent(conn, "i1", "BTCUSDT", "EXECUTED",
                       "2026-12-15T00:00:00+00:00", "2026-12-15T00:01:00+00:00")
        _insert_intent(conn, "i2", "BTCUSDT", "FAILED",
                       "2026-12-15T00:05:00+00:00",
                       reason="broker rejected: insufficient cash")
        _insert_intent(conn, "i3", "ETHUSDT", "EXPIRED",
                       "2026-12-15T00:10:00+00:00",
                       reason="intent expired before execution")
        _insert_intent(conn, "i4", "SOLUSDT", "PENDING",
                       "2026-12-15T00:15:00+00:00")

        conn.execute(
            """
            INSERT INTO positions (symbol, trade_id, side, quantity, entry_price,
                                   entry_time, entry_fee, stop_price)
            VALUES ('SOLUSDT', 'pos1', 'LONG', 1.0, 100.0,
                    '2026-12-15T00:00:00+00:00', 0.1, 95.0)
            """
        )
        conn.execute(
            """
            INSERT INTO risk_state (id, equity_peak, day_start_equity,
                realized_daily_pnl, concurrent_positions, current_day,
                halted, halt_reason, last_known_equity)
            VALUES (1, 10050.0, 10000.0, 10.0, 1, '2026-12-15', 0, NULL, 10010.0)
            """
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_unified_payload_keys_empty_db(tmp_path):
    bare = tmp_path / "bare.db"
    sqlite3.connect(str(bare)).close()

    payload = build_soak_diagnostics_from_db(bare)

    assert set(payload) == EXPECTED_TOP_LEVEL_KEYS
    for section, expected_keys in EXPECTED_SECTION_KEYS.items():
        assert set(payload[section]) == expected_keys, section

    # Zeroed/empty structures across sections.
    assert payload["journal_summary"]["closed_trades"] == 0
    assert payload["journal_summary"]["drawdown"] == {
        "max_drawdown": 0.0,
        "peak_equity": 10000.0,
        "trough_equity": 10000.0,
    }
    assert payload["journal_summary"]["breakeven_scenarios"] == []
    assert payload["trade_breakdown"] == {
        "by_symbol": {},
        "by_side": {},
        "by_exit_reason": {},
    }
    assert payload["intent_audit"]["total_intents"] == 0
    assert payload["friction_breakeven"][
        "configured_round_trip_breakeven_pct"
    ] == pytest.approx(0.30)
    assert payload["trade_excursion"]["overall"]["closed_trades"] == 0
    assert payload["equity_curve"]["curve"] == []
    assert payload["equity_curve"]["drawdown_episodes"] == []
    assert payload["highlights"]["closed_trades"] == 0
    assert payload["highlights"]["final_equity"] == pytest.approx(10000.0)

    json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)


def test_unified_payload_keys_populated_db(tmp_path):
    db_path = _create_populated_db(tmp_path / "populated.db")

    payload = build_soak_diagnostics_from_db(db_path)

    assert set(payload) == EXPECTED_TOP_LEVEL_KEYS
    for section, expected_keys in EXPECTED_SECTION_KEYS.items():
        assert set(payload[section]) == expected_keys, section
    assert payload["summary"] == payload["journal_summary"]
    assert payload["symbol_breakdown"] == payload["trade_breakdown"]

    journal = payload["journal_summary"]
    assert journal["closed_trades"] == 5
    assert journal["expectancy"]["wins"] == 2
    assert journal["expectancy"]["losses"] == 2
    assert journal["expectancy"]["expectancy"] == pytest.approx(2.0)
    assert journal["profit_factor"] == pytest.approx(1.2)
    assert journal["payoff_ratio"] == pytest.approx(1.2)
    assert journal["drawdown"]["max_drawdown"] == pytest.approx(40.0)
    assert journal["drawdown"]["peak_equity"] == pytest.approx(10050.0)
    assert journal["drawdown"]["trough_equity"] == pytest.approx(10010.0)
    assert journal["friction"]["total_fees"] == pytest.approx(4.5)
    assert len(journal["breakeven_scenarios"]) == 6
    assert journal["breakeven_scenarios"][0]["payoff_ratio"] == pytest.approx(0.5)
    assert journal["open_positions_count"] == 1
    assert journal["intents_by_status"] == {
        "EXECUTED": 1,
        "EXPIRED": 1,
        "FAILED": 1,
        "PENDING": 1,
    }

    breakdown = payload["trade_breakdown"]["by_symbol"]
    assert breakdown["BTCUSDT"]["trades"] == 4
    assert breakdown["BTCUSDT"]["net_pnl"] == pytest.approx(40.0)
    assert breakdown["ETHUSDT"]["trades"] == 1
    assert breakdown["ETHUSDT"]["net_pnl"] == pytest.approx(-30.0)

    intent = payload["intent_audit"]
    assert intent["total_intents"] == 4
    assert intent["by_status"]["FAILED"] == 1
    assert intent["rejection_reasons"][0]["reason"] == (
        "broker rejected: insufficient cash"
    )
    assert intent["execution_latency_seconds"]["avg"] == pytest.approx(60.0)

    friction = payload["friction_breakeven"]
    assert friction["configured_round_trip_breakeven_pct"] == pytest.approx(0.30)
    assert friction["realized_journal_friction"]["overall"]["trades"] == 5
    assert friction["volatility_vs_friction"]["BTCUSDT"]["1m"]["bars"] == 300
    assert friction["volatility_vs_friction"]["SOLUSDT"]["1m"]["bars"] == 0

    excursion_overall = payload["trade_excursion"]["overall"]
    assert excursion_overall["closed_trades"] == 5
    assert excursion_overall["covered_trades"] == 3
    assert excursion_overall["avg_mfe_pct"] is not None

    regime = payload["regime_audit"]
    assert regime["by_session"]["asia_00_08"]["trades"] == 3
    assert regime["by_session"]["europe_08_16"]["trades"] == 1
    assert regime["by_session"]["us_16_24"]["trades"] == 1
    regime_total = sum(
        bucket["trades"] for bucket in regime["by_volatility_regime"].values()
    )
    assert regime_total == 5

    execution = payload["execution_quality"]
    fee_overall = execution["fee_rate_consistency"]["overall"]
    assert fee_overall["valid_fee_trades"] == 5
    assert fee_overall["avg_entry_exit_fee_bps"] == pytest.approx(6.5)
    assert execution["candle_fill_slippage"]["matched_entries"] == 3
    assert execution["candle_fill_slippage"]["matched_exits"] == 3

    equity = payload["equity_curve"]
    assert len(equity["curve"]) == 5
    assert equity["summary"]["final_equity"] == pytest.approx(10010.0)
    assert len(equity["drawdown_episodes"]) == 1
    episode = equity["drawdown_episodes"][0]
    assert episode["peak_equity"] == pytest.approx(10050.0)
    assert episode["trough_equity"] == pytest.approx(10010.0)
    assert episode["trades_in_episode"] == 4
    assert episode["recovered"] is False

    highlights = payload["highlights"]
    assert highlights["closed_trades"] == 5
    assert highlights["profit_factor"] == pytest.approx(1.2)
    assert highlights["final_equity"] == pytest.approx(10010.0)
    assert highlights["total_intents"] == 4
    assert highlights["avg_fee_bps"] == pytest.approx(6.5)

    json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)


def test_minimal_journal_only_db(tmp_path):
    db_path = tmp_path / "minimal.db"
    conn = sqlite3.connect(str(db_path))
    try:
        _create_schema(conn)
        _insert_trade(conn, "m1", "BTCUSDT", "LONG", 10.0, 100.0, 101.0,
                      "2026-12-15T00:20:00+00:00", "2026-12-15T00:40:00+00:00",
                      50.0, 1.0, "take_profit")
        conn.commit()
    finally:
        conn.close()

    payload = build_soak_diagnostics_from_db(db_path)

    assert set(payload) == EXPECTED_TOP_LEVEL_KEYS
    assert payload["journal_summary"]["closed_trades"] == 1
    assert payload["trade_breakdown"]["by_symbol"]["BTCUSDT"]["trades"] == 1
    assert payload["intent_audit"]["total_intents"] == 0
    assert payload["trade_excursion"]["overall"]["covered_trades"] == 0
    assert payload["equity_curve"]["summary"]["final_equity"] == pytest.approx(10050.0)
    json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)


def test_since_filter_forwarding(tmp_path):
    db_path = _create_populated_db(tmp_path / "since.db")

    payload = build_soak_diagnostics_from_db(
        db_path, since_exit_time="2026-12-15T01:00:00+00:00", rolling_window=3
    )

    # Sections accepting a filter drop t1 (exit 00:40) / pre-01:00 intents...
    # Equity curve is in exit_time order: t2 (01:40), t5 (02:40),
    # t3 (08:40), t4 (16:40) — recent window (t5,t3,t4) nets -20.
    assert [p["trade_id"] for p in payload["equity_curve"]["curve"]] == [
        "t2",
        "t5",
        "t3",
        "t4",
    ]
    assert payload["equity_curve"]["summary"]["final_equity"] == pytest.approx(9960.0)
    assert payload["trade_breakdown"]["by_symbol"]["BTCUSDT"]["trades"] == 3
    assert payload["intent_audit"]["total_intents"] == 0
    assert payload["execution_quality"]["fee_rate_consistency"]["overall"][
        "closed_trades"
    ] == 4
    # ...while journal summary / friction (no time filter) cover all trades.
    assert payload["journal_summary"]["closed_trades"] == 5
    assert payload["friction_breakeven"]["realized_journal_friction"][
        "overall"
    ]["trades"] == 5

    recent = payload["equity_curve"]["rolling"]["recent_window"]
    assert recent["trades"] == 3
    assert recent["net_pnl"] == pytest.approx(-20.0)


def test_strict_read_only_guarantee(tmp_path):
    db_path = _create_populated_db(tmp_path / "readonly.db")
    before_hash = _file_sha256(db_path)
    before_mtime_ns = db_path.stat().st_mtime_ns

    payload = build_soak_diagnostics_from_db(db_path)
    assert payload["journal_summary"]["closed_trades"] == 5

    assert _file_sha256(db_path) == before_hash
    assert db_path.stat().st_mtime_ns == before_mtime_ns
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db_path) + suffix).exists()


def test_missing_db_and_invalid_inputs_rejected(tmp_path):
    with pytest.raises(FileNotFoundError):
        build_soak_diagnostics_from_db(tmp_path / "missing.db")

    db_path = _create_populated_db(tmp_path / "invalid.db")
    with pytest.raises(ValueError):
        build_soak_diagnostics_from_db(db_path, since_exit_time="not-a-timestamp")
    with pytest.raises(ValueError):
        build_soak_diagnostics_from_db(db_path, since_exit_time="")
    for bad_equity in (0.0, -5.0, float("nan"), float("inf"), True):
        with pytest.raises(ValueError):
            build_soak_diagnostics_from_db(db_path, initial_equity=bad_equity)
    for bad_window in (0, -1, 2.5, True):
        with pytest.raises(ValueError):
            build_soak_diagnostics_from_db(db_path, rolling_window=bad_window)


def test_json_safe_sanitizer():
    @dataclass(frozen=True)
    class Sample:
        value: float
        label: str

    sanitized = _json_safe(
        {
            "dc": Sample(value=1.5, label="x"),
            "nan": float("nan"),
            "pos_inf": math.inf,
            "neg_inf": -math.inf,
            "tuple": (1, 2),
            "set": {3},
            7: "int-key",
        }
    )

    assert sanitized["dc"] == {"value": 1.5, "label": "x"}
    assert sanitized["nan"] is None
    assert sanitized["pos_inf"] == "inf"
    assert sanitized["neg_inf"] is None
    assert sanitized["tuple"] == [1, 2]
    assert sanitized["set"] == [3]
    assert sanitized["7"] == "int-key"
    json.dumps(sanitized, sort_keys=True, allow_nan=False)


def test_cli_main_markdown_and_json(tmp_path, capsys):
    db_path = _create_populated_db(tmp_path / "cli.db")

    assert main(["--db", str(db_path)]) == 0
    markdown = capsys.readouterr().out
    assert "Unified Soak Diagnostics" in markdown
    assert "Executive Summary" in markdown
    assert "Journal Summary" in markdown
    assert "Trade Breakdown" in markdown
    assert "Intent Audit" in markdown
    assert "Friction Breakeven" in markdown
    assert "Trade Excursion" in markdown
    assert "Regime Audit" in markdown
    assert "Execution Quality" in markdown
    assert "Equity Curve & Drawdowns" in markdown
    assert "BTCUSDT" in markdown

    assert (
        main(
            [
                "--db",
                str(db_path),
                "--since",
                "2026-12-15T01:00:00+00:00",
                "--initial-equity",
                "10000",
                "--window",
                "3",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == EXPECTED_TOP_LEVEL_KEYS
    assert payload["rolling_window"] == 3
    assert len(payload["equity_curve"]["curve"]) == 4
    assert payload["journal_summary"]["closed_trades"] == 5


def test_cli_subprocess_module_entrypoint(tmp_path):
    db_path = _create_populated_db(tmp_path / "subprocess.db")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.analysis.soak_diagnostics",
            "--db",
            str(db_path),
            "--window",
            "3",
            "--json",
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert set(payload) == EXPECTED_TOP_LEVEL_KEYS
    assert payload["highlights"]["final_equity"] == pytest.approx(10010.0)
    assert payload["equity_curve"]["rolling"]["recent_window"]["net_pnl"] == (
        pytest.approx(-20.0)
    )
    assert payload["intent_audit"]["total_intents"] == 4
