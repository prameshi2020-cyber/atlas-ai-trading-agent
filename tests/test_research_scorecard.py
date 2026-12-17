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

from app.analysis.research_scorecard import (
    build_research_scorecard_from_candles,
    build_research_scorecard_from_db,
    evaluate_cohort_stress,
    evaluate_readiness_gate,
    format_research_scorecard_markdown,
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


def test_research_scorecard_ast_import_boundary() -> None:
    source = (PROJECT_ROOT / "app/analysis/research_scorecard.py").read_text(encoding="utf-8")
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


def test_cohort_stress_permutation_invariance_and_bootstrap_monotonicity() -> None:
    outcomes = [
        {"pnl": 220.0 if i % 3 == 0 else -80.0, "fee": 10.0, "holding_bars": 8, "modified": False}
        for i in range(24)
    ]
    c1 = evaluate_cohort_stress("test_cohort", outcomes, n_simulations=500, seed=42)
    c2 = evaluate_cohort_stress("test_cohort", outcomes, n_simulations=500, seed=42)
    assert json.dumps(c1, sort_keys=True, allow_nan=False) == json.dumps(
        c2, sort_keys=True, allow_nan=False
    )

    # Permutation preserves exact final equity across all paths
    expected_final = 10_000.0 + sum(r["pnl"] for r in outcomes)
    perm = c1["permutation_mc"]
    assert perm["final_equity_p05"] == pytest.approx(expected_final)
    assert perm["final_equity_median"] == pytest.approx(expected_final)
    assert perm["final_equity_p95"] == pytest.approx(expected_final)

    # Block bootstrap quantiles & DD probabilities are monotonic
    boot = c1["bootstrap_mc"]
    assert boot["final_equity_p05"] <= boot["final_equity_median"] <= boot["final_equity_p95"]
    assert boot["risk_of_dd_10"] >= boot["risk_of_dd_20"] >= boot["risk_of_dd_30"] >= 0.0

    # Friction matrix monotonically decreases PnL when fees > 0
    fm = c1["friction_matrix"]
    assert fm[0]["total_pnl"] == pytest.approx(c1["total_pnl"])
    assert fm[0]["total_pnl"] > fm[1]["total_pnl"] > fm[2]["total_pnl"] > fm[3]["total_pnl"]


def test_readiness_gate_distinguishes_sample_size_vs_core_pass() -> None:
    strong_small = [
        {"pnl": 250.0 if i % 2 == 0 else -70.0, "fee": 10.0, "holding_bars": 6, "modified": False}
        for i in range(16)
    ]
    c_small = evaluate_cohort_stress("small", strong_small, n_simulations=400, seed=7, min_trades_for_gate=30)
    assert c_small["readiness_gate"]["status"] == "PROMISING_NEEDS_MORE_DATA"
    assert c_small["readiness_gate"]["checks"]["adequate_sample_size"] is False

    gate_ready = evaluate_readiness_gate(c_small, min_trades=15)
    assert gate_ready["status"] == "READY_FOR_PAPER_REVIEW"

    losing = [{"pnl": -100.0, "fee": 10.0, "holding_bars": 5, "modified": False} for _ in range(35)]
    c_bad = evaluate_cohort_stress("bad", losing, n_simulations=200, seed=7, min_trades_for_gate=30)
    assert c_bad["readiness_gate"]["status"] == "NOT_READY"


def test_end_to_end_scorecard_determinism_read_only_sqlite_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    df_btc = _make_candles(320, step_minutes=60)
    df_eth = _make_candles(320, step_minutes=60)

    rep1 = build_research_scorecard_from_candles(
        {"BTCUSDT": df_btc, "ETHUSDT": df_eth},
        timeframe="1h",
        min_train_trades=6,
        probability_threshold=0.40,
        n_simulations=300,
        seed=42,
    )
    rep2 = build_research_scorecard_from_candles(
        {"BTCUSDT": df_btc, "ETHUSDT": df_eth},
        timeframe="1h",
        min_train_trades=6,
        probability_threshold=0.40,
        n_simulations=300,
        seed=42,
    )
    assert rep1["advisory_only"] is True
    assert rep1["execution_authority"] == "none"
    assert set(rep1["cohorts"].keys()) == {
        "baseline_oos",
        "baseline_plus_exit",
        "filtered_oos",
        "filtered_plus_exit",
    }
    assert json.dumps(rep1, sort_keys=True, allow_nan=False) == json.dumps(
        rep2, sort_keys=True, allow_nan=False
    )

    md = format_research_scorecard_markdown(rep1)
    assert "## 1. Combined 4-Cohort Capital Preservation Scorecard" in md
    assert "## 2. Attribution & Readiness Gate Breakdown" in md

    # Read-only SQLite immutability test
    db_path = tmp_path / "ro_scorecard.db"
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

    db_rep = build_research_scorecard_from_db(
        db_path,
        timeframe="1h",
        trade_source="backtest",
        min_train_trades=6,
        n_simulations=200,
    )
    assert db_rep["execution_authority"] == "none"
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before_hash
    assert db_path.stat().st_mtime_ns == before_mtime
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db_path) + suffix).exists()

    assert main(["--db", str(db_path), "--timeframe", "1h", "--min-train", "6", "--simulations", "200", "--format", "json"]) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["advisory_only"] is True

    bad_out = tmp_path / "blocked.db"
    with pytest.raises((ValueError, SystemExit)):
        main(["--db", str(db_path), "--timeframe", "1h", "--output", str(bad_out)])
    assert not bad_out.exists()
