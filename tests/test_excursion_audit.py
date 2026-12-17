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

from app.analysis.excursion_audit import (
    build_excursion_audit_from_candles,
    build_excursion_audit_from_db,
    compute_trade_excursions,
    format_excursion_audit_markdown,
    main,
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


def test_excursion_audit_ast_import_boundary() -> None:
    source = (PROJECT_ROOT / "app/analysis/excursion_audit.py").read_text(encoding="utf-8")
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


def test_exact_mae_mfe_math_and_loser_failure_modes() -> None:
    df = _make_candles(90, step_minutes=60)
    # Control bars 70..73 cleanly for deterministic LONG and SHORT excursion math
    df.loc[70, ["open", "high", "low", "close"]] = [100.0, 100.5, 99.5, 100.0]
    df.loc[71, ["open", "high", "low", "close"]] = [100.0, 106.0, 99.0, 104.0]
    df.loc[72, ["open", "high", "low", "close"]] = [104.0, 104.0, 97.0, 98.0]

    # LONG trade enters at bar 70 @ 100.0, peaks at 106.0 (+6%), dips to 97.0 (-3%), exits at 98.0 (loss)
    # -> Huge MFE (+6% vs ~1.3% ATR -> >4 ATR) then reversed -> PROFIT_GIVEBACK_REVERSAL
    long_giveback = {
        "symbol": "BTCUSDT",
        "side": "LONG",
        "entry_time": df.loc[70, "timestamp"],
        "exit_time": df.loc[72, "timestamp"],
        "entry_price": 100.0,
        "exit_price": 98.0,
        "pnl": -20.0,
        "fee": 2.0,
        "exit_reason": "stop_loss",
    }

    # SHORT trade enters at bar 70 @ 100.0, only dips to 99.9 (tiny MFE), spikes to 106.0 (-6% MAE), exits @ 104.0 (loss)
    df.loc[75, ["open", "high", "low", "close"]] = [100.0, 105.0, 99.9, 104.0]
    short_late = {
        "symbol": "BTCUSDT",
        "side": "SHORT",
        "entry_time": df.loc[75, "timestamp"],
        "exit_time": df.loc[75, "timestamp"],
        "entry_price": 100.0,
        "exit_price": 104.0,
        "pnl": -40.0,
        "fee": 2.0,
        "exit_reason": "stop_loss",
    }

    res = compute_trade_excursions({"BTCUSDT": df}, [long_giveback, short_late])
    assert len(res) == 2

    r_long = res[0]
    assert r_long["mfe_pct"] == pytest.approx(6.0)
    assert r_long["mae_pct"] == pytest.approx(3.0)
    assert r_long["holding_bars"] == 3
    assert r_long["bars_to_mfe"] == 2
    assert r_long["bars_to_mae"] == 3
    assert r_long["failure_mode"] == "PROFIT_GIVEBACK_REVERSAL"

    r_short = res[1]
    assert r_short["mfe_pct"] == pytest.approx(0.1)
    assert r_short["mae_pct"] == pytest.approx(5.0)
    assert r_short["failure_mode"] == "LATE_ENTRY_OR_IMMEDIATE_ADVERSE"


def test_strict_causality_future_candles_after_exit_have_zero_effect() -> None:
    df_clean = _make_candles(100, step_minutes=60)
    df_mut = df_clean.copy()
    df_mut.loc[80:, ["open", "high", "low", "close"]] = [9999.0, 12000.0, 1.0, 5000.0]

    trade = {
        "symbol": "BTCUSDT",
        "side": "LONG",
        "entry_time": df_clean.loc[65, "timestamp"],
        "exit_time": df_clean.loc[75, "timestamp"],
        "entry_price": float(df_clean.loc[65, "close"]),
        "exit_price": float(df_clean.loc[75, "close"]),
        "pnl": 15.0,
        "fee": 1.0,
        "exit_reason": "take_profit",
    }

    r1 = compute_trade_excursions({"BTCUSDT": df_clean}, [trade])
    r2 = compute_trade_excursions({"BTCUSDT": df_mut}, [trade])
    assert r1 == r2


def test_end_to_end_determinism_read_only_sqlite_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    df_btc = _make_candles(280, step_minutes=60)
    rep1 = build_excursion_audit_from_candles({"BTCUSDT": df_btc}, timeframe="1h")
    rep2 = build_excursion_audit_from_candles({"BTCUSDT": df_btc}, timeframe="1h")
    assert rep1["advisory_only"] is True
    assert rep1["execution_authority"] == "none"
    assert json.dumps(rep1, sort_keys=True, allow_nan=False) == json.dumps(
        rep2, sort_keys=True, allow_nan=False
    )

    md = format_excursion_audit_markdown(rep1)
    assert "## 1. Overall Excursion Profile" in md
    assert "## 2. Losing Trade Failure Diagnosis" in md
    assert "## 3. Regime x Side Excursion & Edge Ratio Matrix" in md

    # Read-only SQLite check
    db_path = tmp_path / "ro_excursion.db"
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

    db_rep = build_excursion_audit_from_db(db_path, timeframe="1h", trade_source="backtest")
    assert db_rep["analyzed_trades"] == rep1["analyzed_trades"]
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before_hash
    assert db_path.stat().st_mtime_ns == before_mtime
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db_path) + suffix).exists()

    # CLI JSON & fail-closed DB output guard
    assert main(["--db", str(db_path), "--timeframe", "1h", "--format", "json"]) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["execution_authority"] == "none"

    bad_out = tmp_path / "blocked.db"
    with pytest.raises((ValueError, SystemExit)):
        main(["--db", str(db_path), "--timeframe", "1h", "--output", str(bad_out)])
    assert not bad_out.exists()
