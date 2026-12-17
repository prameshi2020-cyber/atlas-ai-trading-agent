from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import sqlite3

import pandas as pd
import pytest

from app.analysis.exit_policy_sim import (
    ExitPolicySpec,
    build_exit_policy_sim_from_candles,
    build_exit_policy_sim_from_db,
    format_exit_policy_markdown,
    main,
    simulate_exit_policies,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _make_candles(count: int, *, step_minutes: int = 60) -> pd.DataFrame:
    t0 = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
    rows: list[dict[str, object]] = []
    base = 100.0
    for i in range(count):
        wave = math.sin(i / 7.5) * 4.0 + (0.06 * i)
        close = max(20.0, base + wave)
        open_p = close - 0.12
        high = max(open_p, close) + 0.6
        low = min(open_p, close) - 0.6
        rows.append(
            {
                "timestamp": (t0 + timedelta(minutes=step_minutes * i)),
                "open": open_p,
                "high": high,
                "low": low,
                "close": close,
                "volume": 25.0,
            }
        )
    return pd.DataFrame(rows)


def test_exit_policy_sim_ast_import_boundary() -> None:
    source = (PROJECT_ROOT / "app/analysis/exit_policy_sim.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = (
        "app.trading",
        "app.risk",
        "app.strategy",
        "requests",
        "httpx",
        "aiohttp",
        "ccxt",
        "socket",
        "urllib.request",
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden), f"forbidden import {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(forbidden), f"forbidden import from {node.module}"


def test_conservative_no_intraday_lookahead_and_gap_fill() -> None:
    df = _make_candles(90, step_minutes=60)
    # Bar 70: entry @ 100.0; spikes to 108 (+8%, > 1 ATR) AND drops to 95 (-5%) on the SAME bar.
    # Conservative rule: stop is NOT armed until end of bar 70, so bar 70 cannot claim BE exit!
    df.loc[70, ["open", "high", "low", "close"]] = [100.0, 108.0, 95.0, 101.0]
    # Bar 71: opens with gap down at 98.0 (below BE=100.0) -> must fill at gap open 98.0, NOT 100.0!
    df.loc[71, ["open", "high", "low", "close"]] = [98.0, 99.0, 94.0, 95.0]

    trade = {
        "symbol": "BTCUSDT",
        "side": "LONG",
        "entry_time": df.loc[70, "timestamp"],
        "exit_time": df.loc[71, "timestamp"],
        "entry_price": 100.0,
        "exit_price": 95.0,
        "quantity": 10.0,  # notional = 1000
        "pnl": -52.0,
        "fee": 2.0,
        "exit_reason": "stop_loss",
    }

    sim = simulate_exit_policies(
        {"BTCUSDT": df},
        [trade],
        policies=(
            ExitPolicySpec(name="baseline"),
            ExitPolicySpec(name="be_1", be_trigger_atr=1.0),
        ),
        exit_slippage_pct=0.0,
    )
    be_row = next(p for p in sim["policies"] if p["policy"] == "be_1")
    # Gap fill at 98.0 on notional 1000 -> raw PnL = -20.0, minus fee 2.0 = -22.0 (NOT -2.0!)
    assert be_row["modified_trades"] == 1
    assert be_row["total_pnl"] == pytest.approx(-22.0)
    assert be_row["exit_reason_counts"] == {"breakeven_stop": 1}


def test_breakeven_and_time_stop_save_giveback_losses() -> None:
    df = _make_candles(95, step_minutes=60)
    # LONG enters at bar 70 @ 100.0, rises cleanly to 105.0 at bar 71, then crashes to 95.0 at bar 73
    df.loc[70, ["open", "high", "low", "close"]] = [100.0, 100.5, 99.8, 100.2]
    df.loc[71, ["open", "high", "low", "close"]] = [100.2, 105.0, 100.1, 104.0]
    df.loc[72, ["open", "high", "low", "close"]] = [104.0, 104.2, 101.0, 101.5]
    df.loc[73, ["open", "high", "low", "close"]] = [101.5, 101.6, 95.0, 95.5]

    trade = {
        "symbol": "BTCUSDT",
        "side": "LONG",
        "entry_time": df.loc[70, "timestamp"],
        "exit_time": df.loc[73, "timestamp"],
        "entry_price": 100.0,
        "exit_price": 95.5,
        "quantity": 10.0,
        "pnl": -47.0,
        "fee": 2.0,
        "exit_reason": "stop_loss",
    }

    sim = simulate_exit_policies(
        {"BTCUSDT": df},
        [trade],
        policies=(
            ExitPolicySpec(name="baseline"),
            ExitPolicySpec(name="be_1", be_trigger_atr=1.0),
            ExitPolicySpec(name="ts_2", time_stop_bars=2),
        ),
        exit_slippage_pct=0.0,
    )
    by_name = {p["policy"]: p for p in sim["policies"]}
    # BE triggers on bar 73 @ 100.0 -> -2.0 (fee only), saving +45.0 vs baseline (-47.0)
    assert by_name["be_1"]["total_pnl"] == pytest.approx(-2.0)
    assert by_name["be_1"]["pnl_delta_vs_baseline"] == pytest.approx(45.0)
    # Time-stop at bar 2 (bar 71 close = 104.0) -> +40.0 - 2.0 = +38.0
    assert by_name["ts_2"]["total_pnl"] == pytest.approx(38.0)
    assert by_name["ts_2"]["exit_reason_counts"] == {"time_stop": 1}


def test_end_to_end_determinism_read_only_sqlite_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    df_btc = _make_candles(280, step_minutes=60)
    rep1 = build_exit_policy_sim_from_candles({"BTCUSDT": df_btc}, timeframe="1h")
    rep2 = build_exit_policy_sim_from_candles({"BTCUSDT": df_btc}, timeframe="1h")

    assert rep1["advisory_only"] is True
    assert rep1["execution_authority"] == "none"
    assert json.dumps(rep1, sort_keys=True, allow_nan=False) == json.dumps(
        rep2, sort_keys=True, allow_nan=False
    )

    md = format_exit_policy_markdown(rep1)
    assert "## 1. Exit Policy Leaderboard" in md
    assert "## 2. Top Overlay Intercept Breakdown" in md

    db_path = tmp_path / "ro_exit_sim.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE market_candles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume REAL NOT NULL,
                timestamp TEXT NOT NULL
            );
            """
        )
        for _, r in df_btc.iterrows():
            conn.execute(
                "INSERT INTO market_candles (symbol, timeframe, open, high, low, close, volume, timestamp) VALUES ('BTCUSDT', '1h', ?, ?, ?, ?, ?, ?)",
                (float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]), float(r["volume"]), r["timestamp"].isoformat()),
            )
        conn.commit()
    finally:
        conn.close()

    before_hash = hashlib.sha256(db_path.read_bytes()).hexdigest()
    before_mtime = db_path.stat().st_mtime_ns

    db_rep = build_exit_policy_sim_from_db(db_path, timeframe="1h", trade_source="backtest")
    assert db_rep["analyzed_trades"] == rep1["analyzed_trades"]
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before_hash
    assert db_path.stat().st_mtime_ns == before_mtime
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db_path) + suffix).exists()

    assert main(["--db", str(db_path), "--timeframe", "1h", "--format", "json"]) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["execution_authority"] == "none"

    bad_out = tmp_path / "blocked.sqlite3"
    with pytest.raises((ValueError, SystemExit)):
        main(["--db", str(db_path), "--timeframe", "1h", "--output", str(bad_out)])
    assert not bad_out.exists()
