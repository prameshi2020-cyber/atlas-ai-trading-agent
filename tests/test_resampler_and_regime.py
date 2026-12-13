"""
Phase 6 P1: regression tests for the causal OHLCV resampler and the
causal market regime classifier.

Covers exact bucket aggregation, incomplete-bucket dropping, strict
causality (future rows/candles never rewrite history), fail-closed input
validation, all four regimes, and end-to-end compatibility with
``calculate_indicators`` -> ``drop_warmup_rows`` -> ``classify_regime``.
"""

import ast
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

from app.analysis.indicators import calculate_indicators, drop_warmup_rows
from app.analysis.regime import (
    REQUIRED_REGIME_COLUMNS,
    RegimeConfig,
    classify_regime,
    classify_regime_series,
)
from app.analysis.resampler import resample_ohlcv, timeframe_to_seconds

PROJECT_ROOT = Path(__file__).resolve().parents[1]

TS = datetime(2026, 1, 1, tzinfo=timezone.utc)


def make_bars(minutes, *, base=100.0):
    """Deterministic valid 1m bars at the given minute offsets."""
    return pd.DataFrame(
        [
            {
                "timestamp": TS + timedelta(minutes=i),
                "open": base + i,
                "high": base + 10 + i,
                "low": base - 10 + i,
                "close": base + 5 + i,
                "volume": 10.0 + i,
            }
            for i in minutes
        ]
    )


# ---------------------------------------------------------------------------
# Import boundary
# ---------------------------------------------------------------------------


def test_new_modules_have_no_trading_risk_strategy_agents_imports():
    forbidden = ("app.trading", "app.risk", "app.strategy", "app.agents")

    for relative in ("app/analysis/resampler.py", "app/analysis/regime.py"):
        tree = ast.parse((PROJECT_ROOT / relative).read_text(encoding="utf-8"))

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(forbidden), (
                        f"{relative}: forbidden import {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert not module.startswith(forbidden), (
                    f"{relative}: forbidden import from {module}"
                )


# ---------------------------------------------------------------------------
# Resampler: exact aggregation
# ---------------------------------------------------------------------------


def test_timeframe_to_seconds_values_and_rejections():
    assert timeframe_to_seconds("1m") == 60
    assert timeframe_to_seconds("15m") == 900
    assert timeframe_to_seconds("1h") == 3_600
    assert timeframe_to_seconds("4h") == 14_400
    assert timeframe_to_seconds("1d") == 86_400
    assert timeframe_to_seconds("1w") == 604_800

    for invalid in ("0m", "99x", "m5", "", "1.5h"):
        with pytest.raises(ValueError):
            timeframe_to_seconds(invalid)

    with pytest.raises(ValueError):
        timeframe_to_seconds(5)  # type: ignore[arg-type]


def test_resample_1m_to_5m_exact_aggregation_and_non_mutation():
    frame = make_bars(range(10))
    snapshot = frame.copy(deep=True)

    result = resample_ohlcv(frame, source_timeframe="1m", target_timeframe="5m")

    pd.testing.assert_frame_equal(frame, snapshot)

    assert result.source_timeframe == "1m"
    assert result.target_timeframe == "5m"
    assert result.input_rows == 10
    assert result.output_rows == 2
    assert result.dropped_incomplete_buckets == 0

    out = result.frame
    assert list(out.columns) == ["timestamp", "open", "high", "low", "close", "volume"]
    assert list(out.index) == [0, 1]
    assert list(out["timestamp"]) == [TS, TS + timedelta(minutes=5)]

    first = out.iloc[0]
    assert first["open"] == 100.0
    assert first["high"] == 114.0
    assert first["low"] == 90.0
    assert first["close"] == 109.0
    assert first["volume"] == 60.0

    second = out.iloc[1]
    assert second["open"] == 105.0
    assert second["high"] == 119.0
    assert second["low"] == 95.0
    assert second["close"] == 114.0
    assert second["volume"] == 85.0


def test_resample_1m_to_15m_exact_aggregation():
    frame = make_bars(range(30))

    result = resample_ohlcv(frame, source_timeframe="1m", target_timeframe="15m")

    assert result.output_rows == 2
    assert result.dropped_incomplete_buckets == 0

    out = result.frame
    assert list(out["timestamp"]) == [TS, TS + timedelta(minutes=15)]

    first = out.iloc[0]
    assert first["open"] == 100.0
    assert first["high"] == 124.0
    assert first["low"] == 90.0
    assert first["close"] == 119.0
    assert first["volume"] == 255.0

    second = out.iloc[1]
    assert second["open"] == 115.0
    assert second["high"] == 139.0
    assert second["low"] == 105.0
    assert second["close"] == 134.0
    assert second["volume"] == 480.0


def test_resample_drops_interior_gap_and_trailing_incomplete_buckets():
    # Complete bucket 00:00, interior gap bucket 00:05 (minutes 5,6 missing),
    # complete bucket 00:10, trailing partial bucket 00:15 (minutes 15,16).
    frame = make_bars([*range(5), 7, 8, 9, *range(10, 15), 15, 16])

    result = resample_ohlcv(frame, source_timeframe="1m", target_timeframe="5m")

    assert result.input_rows == 15
    assert result.output_rows == 2
    assert result.dropped_incomplete_buckets == 2
    assert list(result.frame["timestamp"]) == [TS, TS + timedelta(minutes=10)]

    relaxed = resample_ohlcv(
        frame,
        source_timeframe="1m",
        target_timeframe="5m",
        require_complete_buckets=False,
    )
    assert relaxed.output_rows == 4
    assert relaxed.dropped_incomplete_buckets == 0


def test_resample_causality_appended_partial_candle_never_rewrites_history():
    frame = make_bars(range(10))
    first_pass = resample_ohlcv(frame, source_timeframe="1m", target_timeframe="5m")

    appended = pd.concat(
        [
            frame,
            pd.DataFrame(
                [
                    {
                        "timestamp": TS + timedelta(minutes=10),
                        "open": 500.0,
                        "high": 510.0,
                        "low": 490.0,
                        "close": 505.0,
                        "volume": 1.0,
                    }
                ]
            ),
        ],
        ignore_index=True,
    )
    second_pass = resample_ohlcv(
        appended, source_timeframe="1m", target_timeframe="5m"
    )

    assert second_pass.output_rows == 2
    assert second_pass.dropped_incomplete_buckets == 1
    pd.testing.assert_frame_equal(
        second_pass.frame.reset_index(drop=True), first_pass.frame
    )


def test_resample_rejects_invalid_inputs():
    valid = make_bars(range(10))

    with pytest.raises(TypeError):
        resample_ohlcv({"open": [1.0]}, source_timeframe="1m", target_timeframe="5m")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="missing"):
        resample_ohlcv(
            valid.drop(columns=["volume"]),
            source_timeframe="1m",
            target_timeframe="5m",
        )

    with pytest.raises(ValueError):
        resample_ohlcv(valid, source_timeframe="5m", target_timeframe="1m")

    with pytest.raises(ValueError):
        resample_ohlcv(valid, source_timeframe="1m", target_timeframe="1m")

    with pytest.raises(ValueError):
        resample_ohlcv(valid, source_timeframe="4m", target_timeframe="15m")

    with pytest.raises(ValueError):
        resample_ohlcv(valid, source_timeframe="1m", target_timeframe="99x")

    with pytest.raises(ValueError, match="empty"):
        resample_ohlcv(
            valid.iloc[0:0], source_timeframe="1m", target_timeframe="5m"
        )

    duplicate = valid.copy()
    duplicate.loc[5, "timestamp"] = duplicate.loc[4, "timestamp"]
    with pytest.raises(ValueError, match="duplicate"):
        resample_ohlcv(duplicate, source_timeframe="1m", target_timeframe="5m")

    reordered = valid.iloc[[0, 1, 2, 4, 3, 5, 6, 7, 8, 9]].reset_index(drop=True)
    with pytest.raises(ValueError, match="increasing"):
        resample_ohlcv(reordered, source_timeframe="1m", target_timeframe="5m")

    broken = valid.copy()
    broken.loc[2, "high"] = broken.loc[2, "close"] - 1.0
    with pytest.raises(ValueError, match="geometry"):
        resample_ohlcv(broken, source_timeframe="1m", target_timeframe="5m")

    non_positive = valid.copy()
    non_positive.loc[3, "close"] = 0.0
    with pytest.raises(ValueError, match="positive"):
        resample_ohlcv(non_positive, source_timeframe="1m", target_timeframe="5m")

    negative_volume = valid.copy()
    negative_volume.loc[1, "volume"] = -1.0
    with pytest.raises(ValueError, match="negative"):
        resample_ohlcv(negative_volume, source_timeframe="1m", target_timeframe="5m")

    nan_close = valid.copy()
    nan_close.loc[4, "close"] = float("nan")
    with pytest.raises(ValueError):
        resample_ohlcv(nan_close, source_timeframe="1m", target_timeframe="5m")


# ---------------------------------------------------------------------------
# Regime classifier
# ---------------------------------------------------------------------------


def feature_row(**overrides):
    row = {
        "close": 100.0,
        "ema_9": 100.0,
        "ema_21": 100.0,
        "sma_50": 100.0,
        "atr_14": 0.1,
        "volatility_20": 0.1,
        "price_vs_ema21": 0.0,
        "price_vs_sma50": 0.0,
        "momentum_10": 0.0,
    }
    row.update(overrides)
    return row


def features_frame(*rows):
    return pd.DataFrame(list(rows), columns=list(REQUIRED_REGIME_COLUMNS))


def test_classify_regime_all_four_regimes_and_json_roundtrip():
    trending_up = classify_regime(
        features_frame(
            feature_row(
                ema_9=103.0,
                price_vs_ema21=1.0,
                price_vs_sma50=1.0,
            )
        )
    )
    assert trending_up.regime == "TRENDING_UP"
    assert trending_up.trend_direction == "UP"
    assert trending_up.ema_spread_pct == pytest.approx(3.0)

    trending_down = classify_regime(
        features_frame(
            feature_row(
                ema_9=97.0,
                price_vs_ema21=-1.0,
                price_vs_sma50=-1.0,
            )
        )
    )
    assert trending_down.regime == "TRENDING_DOWN"
    assert trending_down.trend_direction == "DOWN"
    assert trending_down.ema_spread_pct == pytest.approx(-3.0)

    ranging = classify_regime(features_frame(feature_row()))
    assert ranging.regime == "RANGING"
    assert ranging.trend_direction == "NEUTRAL"

    high_vol = classify_regime(
        features_frame(feature_row(ema_9=99.0, atr_14=3.0))
    )
    assert high_vol.regime == "HIGH_VOLATILITY"
    assert high_vol.trend_direction == "DOWN"
    assert high_vol.atr_pct == pytest.approx(3.0)

    high_vol_std = classify_regime(
        features_frame(
            feature_row(
                ema_9=103.0,
                price_vs_ema21=1.0,
                price_vs_sma50=1.0,
                volatility_20=2.5,
            )
        )
    )
    assert high_vol_std.regime == "HIGH_VOLATILITY"
    assert high_vol_std.trend_direction == "UP"

    for snapshot in (trending_up, trending_down, ranging, high_vol, high_vol_std):
        payload = json.loads(json.dumps(snapshot.to_dict(), allow_nan=False))
        assert payload["regime"] == snapshot.regime
        assert all(
            math.isfinite(payload[key])
            for key in ("atr_pct", "ema_spread_pct", "volatility_pct", "price_vs_sma50_pct")
        )


def _causal_features():
    return features_frame(
        feature_row(),
        feature_row(),
        feature_row(
            ema_9=103.0,
            price_vs_ema21=1.0,
            price_vs_sma50=1.0,
        ),
        feature_row(atr_14=3.0),
        feature_row(ema_9=97.0, price_vs_ema21=-1.0, price_vs_sma50=-1.0),
    )


def test_classify_regime_strict_causality_and_series_prefix_parity():
    features = _causal_features()

    at_index_2 = classify_regime(features.iloc[:3])
    assert at_index_2.regime == "TRENDING_UP"

    mutated = features.copy()
    mutated.iloc[3] = feature_row(atr_14=50.0, volatility_20=50.0)
    mutated.iloc[4] = feature_row(
        ema_9=200.0, price_vs_ema21=50.0, price_vs_sma50=50.0
    )

    assert classify_regime(mutated.iloc[:3]) == at_index_2

    series = classify_regime_series(features)
    assert list(series.index) == list(features.index)
    assert series.iloc[2] == "TRENDING_UP"
    assert series.iloc[3] == "HIGH_VOLATILITY"
    assert series.iloc[4] == "TRENDING_DOWN"

    for i in range(len(features)):
        assert series.iloc[i] == classify_regime(features.iloc[: i + 1]).regime


def test_classify_regime_fail_closed_rejections():
    with pytest.raises(TypeError):
        classify_regime([feature_row()])  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="empty"):
        classify_regime(features_frame().iloc[0:0])

    with pytest.raises(ValueError, match="missing"):
        classify_regime(features_frame(feature_row()).drop(columns=["ema_9"]))

    for overrides in (
        {"atr_14": float("nan")},
        {"momentum_10": float("inf")},
        {"close": 0.0},
        {"close": -1.0},
        {"atr_14": -0.1},
    ):
        with pytest.raises(ValueError):
            classify_regime(features_frame(feature_row(**overrides)))

    with pytest.raises(ValueError):
        classify_regime_series(features_frame().iloc[0:0])


def test_regime_config_rejects_invalid_thresholds():
    for kwargs in (
        {"high_volatility_atr_pct": 0.0},
        {"high_volatility_std_pct": -1.0},
        {"trend_ema_spread_pct": float("nan")},
        {"trend_sma50_distance_pct": float("inf")},
        {"high_volatility_atr_pct": True},
    ):
        with pytest.raises(ValueError):
            RegimeConfig(**kwargs)


# ---------------------------------------------------------------------------
# End-to-end compatibility
# ---------------------------------------------------------------------------


def test_resample_indicators_warmup_regime_end_to_end():
    price = 100.0
    rows = []

    for i in range(300):
        if i % 4 == 3:
            price -= 0.3
        else:
            price += 0.1
        rows.append(
            {
                "timestamp": TS + timedelta(minutes=i),
                "open": price,
                "high": price + 1.0,
                "low": price - 1.0,
                "close": price,
                "volume": 100.0,
            }
        )

    frame = pd.DataFrame(rows)

    resampled = resample_ohlcv(frame, source_timeframe="1m", target_timeframe="5m")
    assert resampled.output_rows == 60
    assert resampled.dropped_incomplete_buckets == 0

    featured = drop_warmup_rows(calculate_indicators(resampled.frame))
    assert not featured.empty

    snapshot = classify_regime(featured)

    assert snapshot.regime in {
        "TRENDING_UP",
        "TRENDING_DOWN",
        "RANGING",
        "HIGH_VOLATILITY",
    }
    assert math.isfinite(snapshot.atr_pct)
    assert json.dumps(snapshot.to_dict(), allow_nan=False) is not None
