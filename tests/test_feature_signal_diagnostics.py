"""Regression tests for read-only Phase C feature & signal diagnostics."""
from __future__ import annotations

import numpy as np
import pandas as pd

from app.analysis.atr_sensitivity import _build_features
from app.analysis.feature_signal_diagnostics import (
    _price_forward,
    _trend_regime,
    _volatility_regime,
    render_markdown,
    run_feature_diagnostics,
)


def _synthetic_candles(n: int = 400, seed: int = 42) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    steps = rng.normal(0.0002, 0.006, size=n)
    close = 100.0 * np.exp(np.cumsum(steps))
    open_ = np.concatenate([[100.0], close[:-1]])
    high = np.maximum(open_, close) * (1.0 + rng.uniform(0.001, 0.008, size=n))
    low = np.minimum(open_, close) * (1.0 - rng.uniform(0.001, 0.008, size=n))
    volume = rng.uniform(50.0, 200.0, size=n)
    ts = pd.date_range("2026-01-01", periods=n, freq="1h", tz="UTC")
    return pd.DataFrame({
        "timestamp": ts, "open": open_, "high": high, "low": low, "close": close, "volume": volume,
    })


def test_features_and_regimes_have_no_lookahead_leakage():
    df = _synthetic_candles(220)
    mutated = df.copy()
    mutated.loc[151:, ["open", "high", "low", "close"]] *= 5.0
    mutated.loc[151:, "volume"] *= 10.0

    f_base = _build_features(df, fast_period=9, slow_period=21, atr_period=14)
    f_mut = _build_features(mutated, fast_period=9, slow_period=21, atr_period=14)

    check_cols = [
        "ema_9", "ema_21", "sma_50", "rsi_14", "macd_histogram", "atr_14",
        "price_vs_ema21", "price_vs_sma50", "momentum_10", "momentum_20",
        "volume_ratio", "bb_position",
    ]
    for col in check_cols:
        assert np.isclose(f_base.iloc[150][col], f_mut.iloc[150][col], equal_nan=True)

    assert _trend_regime(df, 150) == _trend_regime(mutated, 150)
    assert _volatility_regime(df, 150) == _volatility_regime(mutated, 150)


def test_price_forward_computes_gross_net_and_cost_drag():
    df = pd.DataFrame({"open": [100.0, 100.0, 105.0], "close": [100.0, 102.0, 110.0]})
    res = _price_forward(df, decision_index=0, horizon=2, side="BUY", fee_pct=0.10, slippage_pct=0.05)
    assert res is not None
    assert np.isclose(res["gross_return_pct"], 10.0)
    assert res["cost_drag_pct"] > 0.25
    assert np.isclose(res["gross_return_pct"] - res["net_return_pct"], res["cost_drag_pct"])


def test_run_feature_diagnostics_splits_discovery_and_holdout_and_keeps_advisory_flags(monkeypatch):
    df = _synthetic_candles(600, seed=7)
    quality = {"rows_closed": len(df), "data_quality": "GOOD"}
    monkeypatch.setattr(
        "app.analysis.feature_signal_diagnostics.load_closed_feed_candles",
        lambda db_path, symbol, timeframe, now=None: (df.copy(), quality),
    )

    report = run_feature_diagnostics(
        symbols=("BTCUSDT",), horizon=6, bootstrap_reps=50, seed=1234,
    )
    assert report["status"] == "HEALTHY"
    assert report["trading_enabled"] is False
    assert report["execution_enabled"] is False
    assert report["assumptions"]["discovery_folds"] == [1, 2, 3]
    assert report["assumptions"]["holdout_folds"] == [4, 5]
    assert len(report["locked_hypotheses_holdout"]) == 8
    for row in report["locked_hypotheses_holdout"]:
        assert row["verdict"] in ("VALIDATED", "REJECTED")
        assert 0.0 <= row["holdout_p_positive_holm"] <= 1.0

    md = render_markdown(report)
    assert "ATLAS Feature & Signal Diagnostic Study" in md
    assert "Locked Hypotheses on Untouched Holdout" in md
    assert "order-book depth" in md
    assert "Funding history is incomplete" in md
