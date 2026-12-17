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

from app.analysis.sensitivity_audit import (
    build_sensitivity_audit_from_candles,
    build_sensitivity_audit_from_db,
    diagnose_parameter_plateau,
    format_sensitivity_audit_markdown,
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


def _cell(thr: float, ts: int | None, pnl: float, trades: int = 12, dd: float = 10.0) -> dict[str, object]:
    return {
        "threshold": thr,
        "time_stop_bars": ts,
        "time_stop_label": "none" if ts is None else f"ts{ts}",
        "trades": trades,
        "modified_trades": 2,
        "win_rate": 0.5,
        "profit_factor": 1.4 if pnl > 0 else 0.7,
        "total_pnl": pnl,
        "avg_pnl": pnl / max(1, trades),
        "pnl_delta_vs_baseline": pnl + 500.0,
        "max_drawdown_pct": dd,
        "survives_2x_fees": pnl > 100.0,
        "positive_net_pnl": pnl > 0.0,
    }


def test_sensitivity_audit_ast_import_boundary() -> None:
    source = (PROJECT_ROOT / "app/analysis/sensitivity_audit.py").read_text(encoding="utf-8")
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


def test_plateau_diagnosis_distinguishes_stable_plateau_vs_isolated_spike() -> None:
    # 3x3 broad profitable plateau
    plateau_grid = [
        [_cell(0.35, 8, 220.0), _cell(0.35, 10, 310.0), _cell(0.35, 12, 260.0)],
        [_cell(0.40, 8, 280.0), _cell(0.40, 10, 450.0), _cell(0.40, 12, 390.0)],
        [_cell(0.45, 8, 120.0), _cell(0.45, 10, 210.0), _cell(0.45, 12, 180.0)],
    ]
    d_plateau = diagnose_parameter_plateau(plateau_grid, baseline_total_pnl=-500.0, min_cell_trades=5)
    assert d_plateau["verdict"] == "STABLE_PLATEAU"
    assert d_plateau["profitable_neighbors"] == 8
    assert d_plateau["neighbor_profitable_ratio"] == pytest.approx(1.0)

    # 3x3 isolated spike surrounded by losses -> high overfit risk
    spike_grid = [
        [_cell(0.35, 8, -200.0), _cell(0.35, 10, -150.0), _cell(0.35, 12, -180.0)],
        [_cell(0.40, 8, -120.0), _cell(0.40, 10, 500.0), _cell(0.40, 12, -90.0)],
        [_cell(0.45, 8, -300.0), _cell(0.45, 10, -250.0), _cell(0.45, 12, -210.0)],
    ]
    d_spike = diagnose_parameter_plateau(spike_grid, baseline_total_pnl=-500.0, min_cell_trades=5)
    assert d_spike["verdict"] == "ISOLATED_SPIKE_OVERFIT_RISK"
    assert d_spike["profitable_neighbors"] == 0


def test_end_to_end_determinism_read_only_sqlite_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    df_btc = _make_candles(320, step_minutes=60)
    df_eth = _make_candles(320, step_minutes=60)

    rep1 = build_sensitivity_audit_from_candles(
        {"BTCUSDT": df_btc, "ETHUSDT": df_eth},
        timeframe="1h",
        min_train_trades=6,
        thresholds=(0.30, 0.35, 0.40),
        time_stops=(None, 10, 12),
    )
    rep2 = build_sensitivity_audit_from_candles(
        {"BTCUSDT": df_btc, "ETHUSDT": df_eth},
        timeframe="1h",
        min_train_trades=6,
        thresholds=(0.30, 0.35, 0.40),
        time_stops=(None, 10, 12),
    )
    assert rep1["advisory_only"] is True
    assert rep1["execution_authority"] == "none"
    assert len(rep1["grid"]) == 3
    assert len(rep1["grid"][0]) == 3
    assert json.dumps(rep1, sort_keys=True, allow_nan=False) == json.dumps(
        rep2, sort_keys=True, allow_nan=False
    )

    md = format_sensitivity_audit_markdown(rep1)
    assert "## 1. 2D Net PnL Grid" in md
    assert "## 3. Anti-Overfitting Plateau Diagnosis" in md

    db_path = tmp_path / "ro_sensitivity.db"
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

    db_rep = build_sensitivity_audit_from_db(
        db_path,
        timeframe="1h",
        trade_source="backtest",
        min_train_trades=6,
        thresholds=(0.35, 0.40),
        time_stops=(None, 12),
    )
    assert db_rep["execution_authority"] == "none"
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before_hash
    assert db_path.stat().st_mtime_ns == before_mtime
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db_path) + suffix).exists()

    assert main(["--db", str(db_path), "--timeframe", "1h", "--min-train", "6", "--thresholds", "0.35,0.40", "--time-stops", "none,12", "--format", "json"]) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["advisory_only"] is True

    bad_out = tmp_path / "blocked.db"
    with pytest.raises((ValueError, SystemExit)):
        main(["--db", str(db_path), "--timeframe", "1h", "--output", str(bad_out)])
    assert not bad_out.exists()
