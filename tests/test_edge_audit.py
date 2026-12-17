from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path

import pandas as pd
import pytest

from app.analysis.edge_audit import (
    build_edge_audit_report_from_candles,
    compute_causal_ev_comparison,
    compute_regime_side_matrix,
    compute_regime_transitions,
    format_edge_audit_markdown,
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
                "timestamp": (t0 + timedelta(minutes=step_minutes * i)).isoformat(),
                "open": open_p,
                "high": high,
                "low": low,
                "close": close,
                "volume": 25.0,
            }
        )
    return pd.DataFrame(rows)


def test_edge_audit_ast_import_boundary() -> None:
    source = (PROJECT_ROOT / "app/analysis/edge_audit.py").read_text(encoding="utf-8")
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


def test_regime_side_matrix_payoff_and_break_even_math() -> None:
    preds = [
        {"regime": "RANGING", "side": "LONG", "pnl": 200.0, "fee": 10.0, "p_win": 0.6},
        {"regime": "RANGING", "side": "LONG", "pnl": -100.0, "fee": 10.0, "p_win": 0.4},
        {"regime": "TRENDING_UP", "side": "SHORT", "pnl": -120.0, "fee": 10.0, "p_win": 0.3},
    ]
    matrix = compute_regime_side_matrix(preds)
    assert len(matrix) == 2
    best = matrix[0]
    assert best["regime"] == "RANGING"
    assert best["side"] == "LONG"
    assert best["payoff_ratio"] == pytest.approx(2.0)
    assert best["break_even_win_rate"] == pytest.approx(1.0 / 3.0)
    assert best["advisory_quarter_kelly"] == pytest.approx(0.25 * (0.5 - 0.5 / 2.0))
    assert best["verdict"] == "POSITIVE_EDGE"

    worst = matrix[1]
    assert worst["verdict"] == "NEGATIVE_EDGE"
    assert worst["advisory_quarter_kelly"] == 0.0


def test_causal_ev_comparison_has_zero_future_leakage() -> None:
    base_preds = [
        {
            "symbol": "BTCUSDT",
            "side": "LONG",
            "entry_time": f"2026-11-01T{i:02d}:00:00+00:00",
            "regime": "RANGING",
            "p_win": 0.45 if i % 2 == 0 else 0.25,
            "pnl": 200.0 if i % 2 == 0 else -100.0,
            "fee": 5.0,
        }
        for i in range(18)
    ]
    mutated_preds = [dict(r) for r in base_preds]
    # Mutate the final trade massively; all earlier causal decisions must be identical.
    mutated_preds[-1]["pnl"] = -999999.0
    mutated_preds[-1]["p_win"] = 0.01

    res_clean = compute_causal_ev_comparison(base_preds, fixed_threshold=0.40, ev_margin=0.03, ev_min_history=6)
    res_mut = compute_causal_ev_comparison(mutated_preds, fixed_threshold=0.40, ev_margin=0.03, ev_min_history=6)

    assert res_clean["status"] == "ok"
    assert res_clean["decisions"][:-1] == res_mut["decisions"][:-1]
    # With 2:1 payoff (200 vs 100), causal break-even WR is ~1/3 (~0.333), +0.03 -> ~0.363
    assert res_clean["mean_causal_break_even_p"] == pytest.approx(1.0 / 3.0, abs=0.02)


def test_regime_transitions_probabilities_sum_to_one() -> None:
    df = _make_candles(220, step_minutes=60)
    trans = compute_regime_transitions({"BTCUSDT": df})
    assert trans["total_classified_bars"] > 100
    assert trans["total_transitions"] == trans["total_classified_bars"] - 1
    for reg, row in trans["transition_probabilities"].items():
        if trans["persistence"][reg]["stay_probability"] is not None:
            assert sum(row.values()) == pytest.approx(1.0, abs=1e-9)


def test_end_to_end_in_memory_and_cli_fail_closed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    df_btc = _make_candles(320, step_minutes=60)
    df_eth = _make_candles(320, step_minutes=60)

    rep1 = build_edge_audit_report_from_candles(
        {"BTCUSDT": df_btc, "ETHUSDT": df_eth},
        timeframe="1h",
        min_train_trades=6,
        ev_min_history=4,
    )
    rep2 = build_edge_audit_report_from_candles(
        {"BTCUSDT": df_btc, "ETHUSDT": df_eth},
        timeframe="1h",
        min_train_trades=6,
        ev_min_history=4,
    )
    assert rep1["advisory_only"] is True
    assert rep1["execution_authority"] == "none"
    assert json.dumps(rep1, sort_keys=True, allow_nan=False) == json.dumps(
        rep2, sort_keys=True, allow_nan=False
    )

    md = format_edge_audit_markdown(rep1)
    assert "## 2. Regime x Side Edge Matrix" in md
    assert "## 3. Causal Dynamic EV Threshold vs. Fixed Threshold" in md
    assert "## 4. Causal Regime Persistence & Markov Transitions" in md

    csv_path = tmp_path / "BTCUSDT_1h.csv"
    df_btc.to_csv(csv_path, index=False)

    assert (
        main(
            [
                "--history-files",
                str(csv_path),
                "--timeframe",
                "1h",
                "--min-train",
                "4",
                "--ev-min-history",
                "3",
                "--format",
                "json",
            ]
        )
        == 0
    )
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["advisory_only"] is True
    assert parsed["execution_authority"] == "none"

    db_out = tmp_path / "forbidden.sqlite"
    with pytest.raises((ValueError, SystemExit)):
        main(
            [
                "--history-files",
                str(csv_path),
                "--timeframe",
                "1h",
                "--output",
                str(db_out),
            ]
        )
    assert not db_out.exists()
