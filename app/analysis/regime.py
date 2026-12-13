"""
Causal market regime classifier for ATLAS.

Consumes feature DataFrames produced by ``calculate_indicators()`` and
classifies the *latest* row into one of four deterministic regimes.
Strictly causal by construction: ``classify_regime`` inspects only
``features.iloc[-1]``, so future rows can never influence the current
classification, and ``classify_regime_series`` labels each row using only
its own prefix.

Fail-closed: NaN/inf indicator values, non-positive close, negative ATR,
missing columns, and invalid thresholds are all rejected with ValueError.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Literal

import pandas as pd

MarketRegime = Literal["TRENDING_UP", "TRENDING_DOWN", "RANGING", "HIGH_VOLATILITY"]
TrendDirection = Literal["UP", "DOWN", "NEUTRAL"]

REQUIRED_REGIME_COLUMNS: tuple[str, ...] = (
    "close",
    "ema_9",
    "ema_21",
    "sma_50",
    "atr_14",
    "volatility_20",
    "price_vs_ema21",
    "price_vs_sma50",
    "momentum_10",
)


@dataclass(frozen=True, slots=True)
class RegimeConfig:
    """Thresholds for the deterministic regime rules (all strictly > 0)."""

    high_volatility_atr_pct: float = 2.5
    high_volatility_std_pct: float = 2.0
    trend_ema_spread_pct: float = 0.15
    trend_sma50_distance_pct: float = 0.25

    def __post_init__(self) -> None:
        for name in (
            "high_volatility_atr_pct",
            "high_volatility_std_pct",
            "trend_ema_spread_pct",
            "trend_sma50_distance_pct",
        ):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or float(value) <= 0.0
            ):
                raise ValueError(f"{name} must be a finite number > 0")


@dataclass(frozen=True, slots=True)
class RegimeSnapshot:
    """Auditable classification of the latest feature row."""

    regime: MarketRegime
    trend_direction: TrendDirection
    atr_pct: float
    ema_spread_pct: float
    volatility_pct: float
    price_vs_sma50_pct: float
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "regime": self.regime,
            "trend_direction": self.trend_direction,
            "atr_pct": float(self.atr_pct),
            "ema_spread_pct": float(self.ema_spread_pct),
            "volatility_pct": float(self.volatility_pct),
            "price_vs_sma50_pct": float(self.price_vs_sma50_pct),
            "reasons": list(self.reasons),
        }


def classify_regime(
    features: pd.DataFrame, *, config: RegimeConfig | None = None
) -> RegimeSnapshot:
    """
    Classify the market regime from the latest row of ``features`` only.

    Deterministic priority: HIGH_VOLATILITY first, then TRENDING_UP /
    TRENDING_DOWN, else RANGING.
    """
    if not isinstance(features, pd.DataFrame):
        raise TypeError("features must be a pandas DataFrame")
    if features.empty:
        raise ValueError("features cannot be empty")

    missing = [
        column for column in REQUIRED_REGIME_COLUMNS if column not in features.columns
    ]
    if missing:
        raise ValueError(f"features missing required columns: {missing}")

    cfg = config or RegimeConfig()
    row = features.iloc[-1]

    values: dict[str, float] = {}
    for column in REQUIRED_REGIME_COLUMNS:
        raw = row[column]
        if isinstance(raw, bool):
            raise ValueError(f"latest row column {column!r} must be numeric, got bool")
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise ValueError(
                f"latest row column {column!r} must be numeric, got {raw!r}"
            ) from None
        if not math.isfinite(value):
            raise ValueError(
                f"latest row column {column!r} must be finite, got {value!r}"
            )
        values[column] = value

    close = values["close"]
    if close <= 0.0:
        raise ValueError("close must be positive")
    if values["atr_14"] < 0.0:
        raise ValueError("atr_14 cannot be negative")

    atr_pct = (values["atr_14"] / close) * 100.0
    ema_spread_pct = ((values["ema_9"] - values["ema_21"]) / close) * 100.0
    volatility_pct = values["volatility_20"]
    price_vs_sma50_pct = values["price_vs_sma50"]

    if (
        atr_pct >= cfg.high_volatility_atr_pct
        or volatility_pct >= cfg.high_volatility_std_pct
    ):
        reasons = []
        if atr_pct >= cfg.high_volatility_atr_pct:
            reasons.append(
                f"atr_pct {atr_pct:.4f} >= high_volatility_atr_pct "
                f"{cfg.high_volatility_atr_pct:.4f}"
            )
        if volatility_pct >= cfg.high_volatility_std_pct:
            reasons.append(
                f"volatility_pct {volatility_pct:.4f} >= high_volatility_std_pct "
                f"{cfg.high_volatility_std_pct:.4f}"
            )
        if ema_spread_pct > 0.0:
            trend_direction: TrendDirection = "UP"
        elif ema_spread_pct < 0.0:
            trend_direction = "DOWN"
        else:
            trend_direction = "NEUTRAL"
        regime: MarketRegime = "HIGH_VOLATILITY"
    elif (
        ema_spread_pct >= cfg.trend_ema_spread_pct
        and price_vs_sma50_pct >= cfg.trend_sma50_distance_pct
        and values["price_vs_ema21"] > 0.0
    ):
        regime = "TRENDING_UP"
        trend_direction = "UP"
        reasons = [
            f"ema_spread_pct {ema_spread_pct:.4f} >= trend_ema_spread_pct "
            f"{cfg.trend_ema_spread_pct:.4f}",
            f"price_vs_sma50_pct {price_vs_sma50_pct:.4f} >= "
            f"trend_sma50_distance_pct {cfg.trend_sma50_distance_pct:.4f}",
            f"price_vs_ema21 {values['price_vs_ema21']:.4f} > 0",
        ]
    elif (
        ema_spread_pct <= -cfg.trend_ema_spread_pct
        and price_vs_sma50_pct <= -cfg.trend_sma50_distance_pct
        and values["price_vs_ema21"] < 0.0
    ):
        regime = "TRENDING_DOWN"
        trend_direction = "DOWN"
        reasons = [
            f"ema_spread_pct {ema_spread_pct:.4f} <= -trend_ema_spread_pct "
            f"{cfg.trend_ema_spread_pct:.4f}",
            f"price_vs_sma50_pct {price_vs_sma50_pct:.4f} <= "
            f"-trend_sma50_distance_pct {cfg.trend_sma50_distance_pct:.4f}",
            f"price_vs_ema21 {values['price_vs_ema21']:.4f} < 0",
        ]
    else:
        regime = "RANGING"
        trend_direction = "NEUTRAL"
        reasons = ["no high-volatility or trend condition met"]

    return RegimeSnapshot(
        regime=regime,
        trend_direction=trend_direction,
        atr_pct=float(atr_pct),
        ema_spread_pct=float(ema_spread_pct),
        volatility_pct=float(volatility_pct),
        price_vs_sma50_pct=float(price_vs_sma50_pct),
        reasons=tuple(reasons),
    )


def classify_regime_series(
    features: pd.DataFrame, *, config: RegimeConfig | None = None
) -> pd.Series:
    """
    Classify every row causally: entry ``i`` equals
    ``classify_regime(features.iloc[: i + 1], config=config).regime``.
    """
    if not isinstance(features, pd.DataFrame):
        raise TypeError("features must be a pandas DataFrame")
    if features.empty:
        raise ValueError("features cannot be empty")

    missing = [
        column for column in REQUIRED_REGIME_COLUMNS if column not in features.columns
    ]
    if missing:
        raise ValueError(f"features missing required columns: {missing}")

    return pd.Series(
        [
            classify_regime(features.iloc[: i + 1], config=config).regime
            for i in range(len(features))
        ],
        index=features.index,
        name="regime",
    )
