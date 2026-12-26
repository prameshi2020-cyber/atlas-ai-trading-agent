"""Independent tests for Phase E alpha discovery: causality, look-ahead, alignment, costs."""
from __future__ import annotations

import numpy as np
import pandas as pd

from app.analysis.alpha_discovery import (
    _compute_symbol_features,
    _price_event,
    align_cross_asset_frames,
    hypothesis_registry_hash,
    render_markdown,
    run_alpha_discovery,
)


def _candles(n: int = 700, seed: int = 99, offset: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    steps = rng.normal(0.0001, 0.007, size=n)
    close = 100.0 * np.exp(np.cumsum(steps))
    open_ = np.concatenate([[100.0], close[:-1]])
    high = np.maximum(open_, close) * (1.0 + rng.uniform(0.001, 0.009, size=n))
    low = np.minimum(open_, close) * (1.0 - rng.uniform(0.001, 0.009, size=n))
    volume = rng.uniform(40.0, 220.0, size=n)
    ts = pd.date_range("2026-01-01", periods=n, freq="1h", tz="UTC") + pd.Timedelta(hours=offset)
    return pd.DataFrame({
        "timestamp": ts, "open": open_, "high": high, "low": low, "close": close, "volume": volume,
    })


def test_causal_features_and_no_lookahead_leakage():
    df = _candles(260, seed=11)
    mutated = df.copy()
    mutated.loc[181:, ["open", "high", "low", "close"]] *= 4.0
    mutated.loc[181:, "volume"] *= 8.0

    f_base = _compute_symbol_features(df)
    f_mut = _compute_symbol_features(mutated)
    for col in ("atr_ratio_168", "vol_ratio_20", "prior_high_48", "prior_low_48", "ret_6", "ret_12", "ret_24"):
        assert np.isclose(f_base.iloc[180][col], f_mut.iloc[180][col], equal_nan=True)
    assert f_base.iloc[180]["trend_regime"] == f_mut.iloc[180]["trend_regime"]


def test_cross_asset_alignment_inner_joins_timestamps_and_computes_basket():
    btc = _candles(120, seed=1, offset=0)
    eth = _candles(120, seed=2, offset=1)  # shifted by 1h -> 119 overlapping timestamps
    sol = _candles(120, seed=3, offset=0)
    aligned, meta = align_cross_asset_frames({"BTCUSDT": btc, "ETHUSDT": eth, "SOLUSDT": sol})
    assert meta["aligned_bars"] == 119
    assert meta["dropped_unaligned_bars"]["ETHUSDT"] == 1
    assert set(aligned) == {"BTCUSDT", "ETHUSDT", "SOLUSDT"}
    assert np.allclose(aligned["BTCUSDT"]["basket_ret_12"], aligned["ETHUSDT"]["basket_ret_12"], equal_nan=True)


def test_cost_model_30bps_and_60bps_round_trip():
    df = pd.DataFrame({
        "open": [100.0, 100.0, 100.0, 100.0],
        "close": [100.0, 100.0, 100.0, 101.0],
    })
    p30 = _price_event(df, decision_index=0, horizon=3, side="BUY", fee_pct=0.10, slippage_pct=0.05)
    p60 = _price_event(df, decision_index=0, horizon=3, side="BUY", fee_pct=0.10, slippage_pct=0.20)
    assert p30 is not None and p60 is not None
    assert 0.29 < p30["cost_drag_pct"] < 0.32
    assert p60["cost_drag_pct"] > p30["cost_drag_pct"] + 0.25


def test_run_alpha_discovery_locks_hash_and_keeps_advisory_flags():
    frames = {
        "BTCUSDT": _candles(650, seed=21),
        "ETHUSDT": _candles(650, seed=22),
        "SOLUSDT": _candles(650, seed=23),
    }
    report = run_alpha_discovery(
        horizons=(12,), bootstrap_reps=40, seed=777, frames_override=frames,
    )
    assert report["locked_hypothesis_hash"] == hypothesis_registry_hash()
    assert report["multiple_testing"]["m_total"] == 3
    assert report["trading_enabled"] is False
    assert report["execution_enabled"] is False
    assert report["live_trading_authorized"] is False
    assert report["funding_coverage"]["synthetic_or_proxy_used"] is False
    for cand in report["candidates"]:
        assert len(cand["per_fold"]) == 5
        assert 0.0 <= cand["holdout_p_positive_holm"] <= 1.0
        assert cand["verdict"] in ("VALIDATED", "REJECTED")
    md = render_markdown(report)
    assert "ATLAS Research Phase E" in md
    assert "M_total" in md
