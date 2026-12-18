"""
Offline, read-only daily LONG_ONLY trend-following research module for ATLAS.

Strategy rule (pre-registered baseline):
- Simple Moving Average (default: ``SMA50``) with ATR-scaled hysteresis bands
  (default: ``+-0.5 * ATR14``).
- Enters LONG (``BUY``) on close strictly above ``SMA + k * ATR``.
- Exits to CASH (``SELL``) on close strictly below ``SMA - k * ATR``.
- Holds state (``HOLD``) inside the band; ``SELL`` NEVER opens a SHORT position.
- Execution in ``simulate_long_only_spot`` fills strictly on the next bar's open
  (``open[t+1]``) with two-way fee and slippage charges.
- Optional causal volatility-target overlay scales exposure using strictly lagged
  (``shift(1)``) realized volatility, capped at ``<= 1.0`` (no leverage), with a
  configurable rebalancing deadband to suppress tiny turnover orders.

Architecture guarantees:
- Strictly offline and advisory: never imports ``app.trading``, ``app.risk``,
  ``app.strategy``, ``app.database``, SQLite drivers, or network clients.
- Fail-closed & deterministic: refuses database paths, non-finite inputs,
  non-positive prices, negative ATR, or invalid configuration values.
- Strict JSON serialization (``allow_nan=False`` compatible).
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
from typing import Any

import numpy as np
import pandas as pd

from app.analysis.history_loader import FORBIDDEN_DB_SUFFIXES, load_ohlcv_file
from app.analysis.indicators import calculate_indicators
from app.analysis.multi_asset_history import stitch_history_chunks
from app.analysis.research_gate import DataQualityConfig, validate_ohlcv_frame
from app.analysis.strategy import Action, Signal

ANNUAL_DAYS_DEFAULT = 365.0
DEFAULT_START_IDX = 205
_REQUIRED_PRICE_COL = "close"
_MIN_EQUITY_FLOOR = 1e-6


def _reject_db_path(path: Path, *, label: str) -> None:
    suffix = path.suffix.lower()
    if suffix in FORBIDDEN_DB_SUFFIXES or path.name.lower() == "atlas.db":
        raise ValueError(f"refusing database path for {label}: {path}")


def _is_real_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))


def _finite_float_scalar(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if pd.isna(value):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _finite_or_zero(value: Any) -> float:
    num = _finite_float_scalar(value)
    return 0.0 if num is None else num


def _format_price(value: float) -> str:
    abs_v = abs(value)
    if abs_v >= 1000.0:
        return f"{value:,.2f}"
    if abs_v >= 1.0:
        return f"{value:.4f}".rstrip("0").rstrip(".")
    return f"{value:.6f}".rstrip("0").rstrip(".")


def _hold(symbol: str, reason: str) -> Signal:
    return Signal(
        symbol=symbol,
        action="HOLD",
        score=0.0,
        confidence=0.0,
        reasons=[reason],
    )


@dataclass(frozen=True, slots=True)
class DailyTrendATRConfig:
    """Configuration for the LONG_ONLY daily SMA + ATR hysteresis strategy."""

    sma_window: int = 50
    atr_period: int = 14
    hysteresis_atr_k: float = 0.5
    long_only: bool = True

    def __post_init__(self) -> None:
        if isinstance(self.sma_window, bool) or not isinstance(self.sma_window, int) or self.sma_window < 2:
            raise ValueError(f"sma_window must be an integer >= 2, got {self.sma_window!r}")
        if isinstance(self.atr_period, bool) or not isinstance(self.atr_period, int) or self.atr_period < 1:
            raise ValueError(f"atr_period must be an integer >= 1, got {self.atr_period!r}")
        if not _is_real_number(self.hysteresis_atr_k) or not math.isfinite(float(self.hysteresis_atr_k)):
            raise ValueError(f"hysteresis_atr_k must be a finite number, got {self.hysteresis_atr_k!r}")
        if float(self.hysteresis_atr_k) < 0.0:
            raise ValueError(f"hysteresis_atr_k must be >= 0.0, got {self.hysteresis_atr_k!r}")
        if self.long_only is not True:
            raise ValueError("DailyTrendATRConfig enforces LONG_ONLY Spot research mode (long_only=True)")
        object.__setattr__(self, "hysteresis_atr_k", float(self.hysteresis_atr_k))


@dataclass(frozen=True, slots=True)
class VolTargetConfig:
    """Causal, unlevered volatility-targeting overlay configuration."""

    target_ann_vol: float = 0.20
    lookback_days: int = 30
    min_rebalance_delta: float = 0.05
    min_weight: float = 0.0
    max_weight: float = 1.0
    warmup_weight: float = 1.0
    annual_days: float = ANNUAL_DAYS_DEFAULT

    def __post_init__(self) -> None:
        if not _is_real_number(self.target_ann_vol) or not math.isfinite(float(self.target_ann_vol)) or float(self.target_ann_vol) <= 0.0:
            raise ValueError("target_ann_vol must be a finite number > 0")
        if isinstance(self.lookback_days, bool) or not isinstance(self.lookback_days, int) or self.lookback_days < 2:
            raise ValueError("lookback_days must be an integer >= 2")
        if not _is_real_number(self.min_rebalance_delta) or not (0.0 <= float(self.min_rebalance_delta) <= 1.0):
            raise ValueError("min_rebalance_delta must lie in [0.0, 1.0]")
        if not _is_real_number(self.min_weight) or not _is_real_number(self.max_weight):
            raise ValueError("min_weight and max_weight must be numeric")
        min_w = float(self.min_weight)
        max_w = float(self.max_weight)
        if not (math.isfinite(min_w) and math.isfinite(max_w) and 0.0 <= min_w <= max_w <= 1.0):
            raise ValueError("weights must satisfy 0.0 <= min_weight <= max_weight <= 1.0 (no leverage)")
        if not _is_real_number(self.warmup_weight) or not (min_w <= float(self.warmup_weight) <= max_w):
            raise ValueError("warmup_weight must lie in [min_weight, max_weight]")
        if not _is_real_number(self.annual_days) or not math.isfinite(float(self.annual_days)) or float(self.annual_days) <= 0.0:
            raise ValueError("annual_days must be a finite number > 0")
        object.__setattr__(self, "target_ann_vol", float(self.target_ann_vol))
        object.__setattr__(self, "min_rebalance_delta", float(self.min_rebalance_delta))
        object.__setattr__(self, "min_weight", min_w)
        object.__setattr__(self, "max_weight", max_w)
        object.__setattr__(self, "warmup_weight", float(self.warmup_weight))
        object.__setattr__(self, "annual_days", float(self.annual_days))


@dataclass(frozen=True, slots=True)
class SpotTrade:
    symbol: str
    entry_time: str
    exit_time: str
    entry_price: float
    exit_price: float
    return_pct: float
    log_return_bps: float
    hold_days: float
    exit_reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "entry_time": self.entry_time,
            "exit_time": self.exit_time,
            "entry_price": round(self.entry_price, 8),
            "exit_price": round(self.exit_price, 8),
            "return_pct": round(self.return_pct, 6),
            "log_return_bps": round(self.log_return_bps, 4),
            "hold_days": round(self.hold_days, 4),
            "exit_reason": self.exit_reason,
        }


@dataclass(frozen=True, slots=True)
class EquityMetrics:
    total_return_pct: float
    cagr_pct: float
    max_drawdown_pct: float
    sharpe: float
    calmar: float
    annual_volatility_pct: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_return_pct": round(_finite_or_zero(self.total_return_pct), 4),
            "cagr_pct": round(_finite_or_zero(self.cagr_pct), 4),
            "max_drawdown_pct": round(_finite_or_zero(self.max_drawdown_pct), 4),
            "sharpe": round(_finite_or_zero(self.sharpe), 4),
            "calmar": round(_finite_or_zero(self.calmar), 4),
            "annual_volatility_pct": round(_finite_or_zero(self.annual_volatility_pct), 4),
        }


@dataclass(frozen=True, slots=True)
class AssetDailyTrendSummary:
    symbol: str
    bars_total: int
    bars_evaluated: int
    start_date: str
    end_date: str
    closed_trades: int
    exposure_pct: float
    buy_and_hold: EquityMetrics
    strategy: EquityMetrics
    latest_signal: str
    latest_state: str
    latest_close: float
    latest_sma: float | None
    latest_atr: float | None
    latest_upper_band: float | None
    latest_lower_band: float | None
    latest_distance_to_trigger_pct: float | None
    latest_reasons: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "bars_total": self.bars_total,
            "bars_evaluated": self.bars_evaluated,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "closed_trades": self.closed_trades,
            "exposure_pct": round(_finite_or_zero(self.exposure_pct), 4),
            "buy_and_hold": self.buy_and_hold.to_dict(),
            "strategy": self.strategy.to_dict(),
            "latest_signal": self.latest_signal,
            "latest_state": self.latest_state,
            "latest_close": round(_finite_or_zero(self.latest_close), 8),
            "latest_sma": round(self.latest_sma, 8) if self.latest_sma is not None else None,
            "latest_atr": round(self.latest_atr, 8) if self.latest_atr is not None else None,
            "latest_upper_band": round(self.latest_upper_band, 8) if self.latest_upper_band is not None else None,
            "latest_lower_band": round(self.latest_lower_band, 8) if self.latest_lower_band is not None else None,
            "latest_distance_to_trigger_pct": (
                round(self.latest_distance_to_trigger_pct, 4)
                if self.latest_distance_to_trigger_pct is not None
                else None
            ),
            "latest_reasons": list(self.latest_reasons),
        }


@dataclass(frozen=True, slots=True)
class DailyTrendReport:
    generated_at_utc: str
    strategy_config: DailyTrendATRConfig
    vol_target_config: VolTargetConfig
    fee_pct: float
    slippage_pct: float
    start_idx: int
    window_start: str
    window_end: str
    evaluated_bars: int
    assets: list[AssetDailyTrendSummary]
    portfolio_buy_and_hold: EquityMetrics
    portfolio_raw: EquityMetrics
    portfolio_vol_targeted: EquityMetrics
    vol_target_avg_weight_pct: float
    vol_target_latest_weight_pct: float
    vol_target_rebalance_days: int
    vol_target_total_turnover: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": "OFFLINE_ADVISORY_ONLY",
            "generated_at_utc": self.generated_at_utc,
            "strategy_config": {
                "sma_window": self.strategy_config.sma_window,
                "atr_period": self.strategy_config.atr_period,
                "hysteresis_atr_k": self.strategy_config.hysteresis_atr_k,
                "long_only": self.strategy_config.long_only,
            },
            "vol_target_config": {
                "target_ann_vol": self.vol_target_config.target_ann_vol,
                "lookback_days": self.vol_target_config.lookback_days,
                "min_rebalance_delta": self.vol_target_config.min_rebalance_delta,
                "min_weight": self.vol_target_config.min_weight,
                "max_weight": self.vol_target_config.max_weight,
                "warmup_weight": self.vol_target_config.warmup_weight,
                "annual_days": self.vol_target_config.annual_days,
            },
            "execution_assumptions": {
                "fill_timing": "next_bar_open",
                "fee_pct_per_leg": self.fee_pct,
                "slippage_pct_per_leg": self.slippage_pct,
                "round_trip_cost_pct": round(2.0 * (self.fee_pct + self.slippage_pct), 6),
                "start_idx": self.start_idx,
            },
            "window": {
                "start": self.window_start,
                "end": self.window_end,
                "evaluated_bars": self.evaluated_bars,
            },
            "portfolio": {
                "buy_and_hold_ew": self.portfolio_buy_and_hold.to_dict(),
                "strategy_raw_ew": self.portfolio_raw.to_dict(),
                "strategy_vol_targeted_ew": self.portfolio_vol_targeted.to_dict(),
                "vol_target_avg_weight_pct": round(_finite_or_zero(self.vol_target_avg_weight_pct), 4),
                "vol_target_latest_weight_pct": round(_finite_or_zero(self.vol_target_latest_weight_pct), 4),
                "vol_target_rebalance_days": self.vol_target_rebalance_days,
                "vol_target_total_turnover": round(_finite_or_zero(self.vol_target_total_turnover), 6),
            },
            "assets": [a.to_dict() for a in self.assets],
        }

    def format_markdown(self) -> str:
        rt_cost = 2.0 * (self.fee_pct + self.slippage_pct)
        lines = [
            "# ATLAS Daily Trend ATR Research Report (Offline Advisory Only)",
            "",
            f"- **Window:** `{self.window_start}` -> `{self.window_end}` (`{self.evaluated_bars}` aligned daily bars, `start_idx={self.start_idx}`)",
            f"- **Rule:** `LONG_ONLY` `SMA{self.strategy_config.sma_window}` +/- `{self.strategy_config.hysteresis_atr_k}` x `ATR{self.strategy_config.atr_period}` (fill: `open[t+1]`, RT cost: `{rt_cost:.2f}%`)",
            f"- **Vol-Target Overlay:** target `{self.vol_target_config.target_ann_vol * 100:.0f}%` ann. vol, lookback `{self.vol_target_config.lookback_days}d`, deadband `{self.vol_target_config.min_rebalance_delta * 100:.1f}%`, max weight `{self.vol_target_config.max_weight * 100:.0f}%`",
            "",
            "## Portfolio Summary (Equal-Weight, Daily Rebalanced)",
            "",
            "| Portfolio | CAGR | MaxDD | Sharpe | Calmar | AnnVol | Extra |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | :--- |",
            f"| Buy & Hold EW | {self.portfolio_buy_and_hold.cagr_pct:+.1f}% | {self.portfolio_buy_and_hold.max_drawdown_pct:.1f}% | {self.portfolio_buy_and_hold.sharpe:.2f} | {self.portfolio_buy_and_hold.calmar:.2f} | {self.portfolio_buy_and_hold.annual_volatility_pct:.1f}% | 100% exposure |",
            f"| Strategy Raw EW | {self.portfolio_raw.cagr_pct:+.1f}% | {self.portfolio_raw.max_drawdown_pct:.1f}% | {self.portfolio_raw.sharpe:.2f} | {self.portfolio_raw.calmar:.2f} | {self.portfolio_raw.annual_volatility_pct:.1f}% | LONG/CASH |",
            f"| Strategy + VolTarget | {self.portfolio_vol_targeted.cagr_pct:+.1f}% | {self.portfolio_vol_targeted.max_drawdown_pct:.1f}% | {self.portfolio_vol_targeted.sharpe:.2f} | {self.portfolio_vol_targeted.calmar:.2f} | {self.portfolio_vol_targeted.annual_volatility_pct:.1f}% | avg_w={self.vol_target_avg_weight_pct:.0f}%, latest_w={self.vol_target_latest_weight_pct:.0f}%, rebal={self.vol_target_rebalance_days}, TO={self.vol_target_total_turnover:.2f}x |",
            "",
            "## Per-Asset Performance & Latest Causal State",
            "",
            "| Symbol | B&H CAGR/DD/S | Strat CAGR/DD/S | Trades | Exp% | State | Latest Signal | Close | Band [Low, High] | Trigger Dist |",
            "| :--- | :---: | :---: | ---: | ---: | :---: | :---: | ---: | :---: | :---: |",
        ]
        for a in self.assets:
            bh_s = f"{a.buy_and_hold.cagr_pct:+.1f}% / {a.buy_and_hold.max_drawdown_pct:.1f}% / {a.buy_and_hold.sharpe:.2f}"
            st_s = f"{a.strategy.cagr_pct:+.1f}% / {a.strategy.max_drawdown_pct:.1f}% / {a.strategy.sharpe:.2f}"
            band = (
                f"[{_format_price(a.latest_lower_band)}, {_format_price(a.latest_upper_band)}]"
                if (a.latest_lower_band is not None and a.latest_upper_band is not None)
                else "n/a"
            )
            if a.latest_distance_to_trigger_pct is None:
                trig_s = "n/a"
            elif a.latest_state == "CASH":
                trig_s = f"{a.latest_distance_to_trigger_pct:+.1f}% to BUY"
            else:
                trig_s = f"{a.latest_distance_to_trigger_pct:+.1f}% vs SELL"
            lines.append(
                f"| `{a.symbol}` | {bh_s} | {st_s} | {a.closed_trades} | {a.exposure_pct:.0f}% | `{a.latest_state}` | `{a.latest_signal}` | {_format_price(a.latest_close)} | {band} | {trig_s} |"
            )
        lines.append("")
        lines.append("> Strictly offline research output — never places orders or mutates `data/atlas.db`.")
        return "\n".join(lines)


def _compute_wilder_atr_causal(features: pd.DataFrame, period: int) -> pd.Series:
    high = pd.to_numeric(features["high"], errors="coerce").astype(float)
    low = pd.to_numeric(features["low"], errors="coerce").astype(float)
    close = pd.to_numeric(features["close"], errors="coerce").astype(float)
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    invalid_ohlc = (high < low) | (high <= 0.0) | (low <= 0.0) | (close <= 0.0)
    tr = tr.mask(invalid_ohlc, np.nan)
    return tr.ewm(alpha=1.0 / float(period), min_periods=period, adjust=False).mean()


def _resolve_atr_series(features: pd.DataFrame, atr_period: int) -> pd.Series | None:
    col_name = f"atr_{atr_period}"
    if col_name in features.columns:
        return pd.to_numeric(features[col_name], errors="coerce").astype(float)
    if all(c in features.columns for c in ("high", "low", "close")):
        return _compute_wilder_atr_causal(features, atr_period)
    return None


def prepare_daily_feature_frame(ohlcv_frame: pd.DataFrame) -> pd.DataFrame:
    """Sort chronologically by UTC timestamp and append canonical ATLAS indicators."""
    if ohlcv_frame is None or ohlcv_frame.empty:
        raise ValueError("OHLCV dataframe cannot be empty")
    work = ohlcv_frame.copy()
    if "timestamp" in work.columns:
        ts = pd.to_datetime(work["timestamp"], utc=True, errors="coerce")
        if ts.isna().any():
            raise ValueError("OHLCV dataframe contains invalid timestamps")
        work["timestamp"] = ts
        work = work.sort_values("timestamp").reset_index(drop=True)
    return calculate_indicators(work).reset_index(drop=True)


def compute_hysteresis_bands_and_actions(
    features: pd.DataFrame,
    config: DailyTrendATRConfig | None = None,
) -> pd.DataFrame:
    """
    Causally compute SMA, hysteresis bands, target state (0=CASH, 1=LONG),
    and transition actions (``BUY``, ``SELL``, ``HOLD``) for every bar.
    """
    cfg = config if config is not None else DailyTrendATRConfig()
    if features is None or features.empty:
        raise ValueError("Feature dataframe is empty")
    if _REQUIRED_PRICE_COL not in features.columns:
        raise ValueError(f"Feature dataframe missing required column {_REQUIRED_PRICE_COL!r}")

    close_s = pd.to_numeric(features["close"], errors="coerce").astype(float)
    sma_s = close_s.rolling(window=cfg.sma_window, min_periods=cfg.sma_window).mean()
    atr_s = _resolve_atr_series(features, cfg.atr_period)

    n = len(features)
    closes = close_s.to_numpy(dtype=float)
    smas = sma_s.to_numpy(dtype=float)
    atrs = atr_s.to_numpy(dtype=float) if atr_s is not None else np.full(n, np.nan, dtype=float)

    upper = np.full(n, np.nan, dtype=float)
    lower = np.full(n, np.nan, dtype=float)
    states = np.zeros(n, dtype=int)
    actions: list[Action] = ["HOLD"] * n

    cur_state = 0
    for i in range(n):
        c = closes[i]
        m = smas[i]
        a = atrs[i]
        if i >= cfg.sma_window and math.isfinite(m) and math.isfinite(c) and math.isfinite(a) and m > 0.0 and c > 0.0 and a >= 0.0:
            hi_thr = m + cfg.hysteresis_atr_k * a
            lo_thr = m - cfg.hysteresis_atr_k * a
            upper[i] = hi_thr
            lower[i] = lo_thr
            if cur_state == 0 and c > hi_thr:
                cur_state = 1
                actions[i] = "BUY"
            elif cur_state == 1 and c < lo_thr:
                cur_state = 0
                actions[i] = "SELL"
        states[i] = cur_state

    return pd.DataFrame(
        {
            "close": closes,
            "sma": smas,
            "atr": atrs,
            "upper_band": upper,
            "lower_band": lower,
            "state": states,
            "action": actions,
        },
        index=features.index,
    )


class DailyTrendATRStrategy:
    """
    Stateless, strictly causal LONG_ONLY daily trend-following strategy.

    Replays the hysteresis state exclusively from the supplied feature prefix
    ending at ``features.iloc[-1]`` so calling order never mutates internal state.
    """

    def __init__(self, config: DailyTrendATRConfig | None = None) -> None:
        self.config = config if config is not None else DailyTrendATRConfig()

    def generate_signal(self, symbol: str, features: pd.DataFrame) -> Signal:
        if features is None or features.empty:
            raise ValueError("Feature dataframe is empty")

        min_bars = max(self.config.sma_window + 1, self.config.atr_period)
        if len(features) < min_bars:
            return _hold(symbol, f"insufficient lookback bars ({len(features)} < {min_bars})")

        if _REQUIRED_PRICE_COL not in features.columns:
            return _hold(symbol, f"missing required column {_REQUIRED_PRICE_COL!r}")

        atr_s = _resolve_atr_series(features, self.config.atr_period)
        if atr_s is None:
            return _hold(symbol, f"missing atr_{self.config.atr_period} and OHLC columns")

        table = compute_hysteresis_bands_and_actions(features, self.config)
        last = table.iloc[-1]
        c = _finite_float_scalar(last["close"])
        m = _finite_float_scalar(last["sma"])
        a = _finite_float_scalar(last["atr"])
        hi_thr = _finite_float_scalar(last["upper_band"])
        lo_thr = _finite_float_scalar(last["lower_band"])
        action: Action = last["action"]
        state = int(last["state"])

        if c is None or c <= 0.0 or m is None or m <= 0.0 or a is None or a < 0.0 or hi_thr is None or lo_thr is None:
            return _hold(symbol, "incomplete or invalid close/SMA/ATR on latest bar")

        denom = max(a, c * 0.001)
        if action == "BUY":
            margin = min(1.0, max(0.0, (c - hi_thr) / denom))
            score = round(min(1.0, 0.55 + 0.45 * margin), 4)
            return Signal(
                symbol=symbol,
                action="BUY",
                score=score,
                confidence=score,
                reasons=[
                    f"Close ({c:.4g}) crossed above SMA{self.config.sma_window}+{self.config.hysteresis_atr_k}*ATR ({hi_thr:.4g})",
                    "LONG_ONLY entry transition (CASH -> LONG)",
                ],
            )
        if action == "SELL":
            margin = min(1.0, max(0.0, (lo_thr - c) / denom))
            score = round(-min(1.0, 0.55 + 0.45 * margin), 4)
            return Signal(
                symbol=symbol,
                action="SELL",
                score=score,
                confidence=abs(score),
                reasons=[
                    f"Close ({c:.4g}) crossed below SMA{self.config.sma_window}-{self.config.hysteresis_atr_k}*ATR ({lo_thr:.4g})",
                    "LONG_ONLY exit transition (LONG -> CASH, never opens SHORT)",
                ],
            )

        state_label = "LONG" if state == 1 else "CASH"
        return _hold(
            symbol,
            f"maintaining {state_label} state (close={c:.4g}, band=[{lo_thr:.4g}, {hi_thr:.4g}])",
        )


def simulate_long_only_spot(
    symbol: str,
    frame: pd.DataFrame,
    actions: Sequence[str],
    *,
    start_idx: int | None = None,
    fee_pct: float = 0.10,
    slippage_pct: float = 0.05,
    config: DailyTrendATRConfig | None = None,
) -> tuple[pd.Series, list[SpotTrade], float]:
    """
    Isolated LONG_ONLY Spot simulator with strict next-bar-open fills.

    - ``actions[i - 1] == "BUY"`` enters LONG at ``open[i]`` if currently flat.
    - ``actions[i - 1] == "SELL"`` exits LONG to CASH at ``open[i]`` if holding.
    - Never opens a SHORT position under any condition.
    """
    cfg = config if config is not None else DailyTrendATRConfig()
    if frame is None or frame.empty:
        raise ValueError(f"{symbol}: OHLC frame cannot be empty")
    for col in ("timestamp", "open", "close"):
        if col not in frame.columns:
            raise ValueError(f"{symbol}: OHLC frame missing required column {col!r}")
    if len(actions) != len(frame):
        raise ValueError(f"{symbol}: actions length ({len(actions)}) != frame length ({len(frame)})")
    if not _is_real_number(fee_pct) or not math.isfinite(float(fee_pct)) or not (0.0 <= float(fee_pct) < 50.0):
        raise ValueError(f"fee_pct must be finite and in [0.0, 50.0), got {fee_pct!r}")
    if not _is_real_number(slippage_pct) or not math.isfinite(float(slippage_pct)) or not (0.0 <= float(slippage_pct) < 50.0):
        raise ValueError(f"slippage_pct must be finite and in [0.0, 50.0), got {slippage_pct!r}")

    eff_start = max(cfg.sma_window + 1, cfg.atr_period) if start_idx is None else start_idx
    if isinstance(eff_start, bool) or not isinstance(eff_start, int) or eff_start <= 0 or eff_start >= len(frame):
        raise ValueError(f"{symbol}: start_idx ({eff_start}) must be an integer in [1, {len(frame) - 1}]")

    ts = pd.to_datetime(frame["timestamp"], utc=True, errors="coerce")
    if ts.isna().any() or not ts.is_monotonic_increasing:
        raise ValueError(f"{symbol}: timestamps must be valid, UTC-convertible, and non-decreasing")

    opens = pd.to_numeric(frame["open"], errors="coerce").to_numpy(dtype=float)
    closes = pd.to_numeric(frame["close"], errors="coerce").to_numpy(dtype=float)
    if not (np.isfinite(opens[eff_start:]).all() and np.isfinite(closes[eff_start:]).all()):
        raise ValueError(f"{symbol}: non-finite open/close price inside evaluation window")
    if (opens[eff_start:] <= 0.0).any() or (closes[eff_start:] <= 0.0).any():
        raise ValueError(f"{symbol}: non-positive open/close price inside evaluation window")

    fee = float(fee_pct) / 100.0
    slip = float(slippage_pct) / 100.0
    n = len(frame)

    eq = np.ones(n, dtype=float)
    cur_eq = 1.0
    pos = 0  # strictly 0 (CASH) or 1 (LONG)
    entry_px_eff = 0.0
    entry_eq = 1.0
    entry_ts: pd.Timestamp | None = None
    in_mkt = 0
    trades: list[SpotTrade] = []

    def close_position(bar_i: int, raw_px: float, reason: str) -> None:
        nonlocal cur_eq, pos, entry_ts
        exit_eff = raw_px * (1.0 - slip)
        mult = (exit_eff / entry_px_eff) * (1.0 - fee) * (1.0 - fee)
        cur_eq = max(_MIN_EQUITY_FLOOR, entry_eq * mult)
        assert entry_ts is not None
        hold_days = max(0.0, (ts.iloc[bar_i] - entry_ts).total_seconds() / 86400.0)
        trades.append(
            SpotTrade(
                symbol=symbol,
                entry_time=entry_ts.isoformat(),
                exit_time=ts.iloc[bar_i].isoformat(),
                entry_price=entry_px_eff,
                exit_price=exit_eff,
                return_pct=(mult - 1.0) * 100.0,
                log_return_bps=math.log(max(_MIN_EQUITY_FLOOR, mult)) * 10_000.0,
                hold_days=hold_days,
                exit_reason=reason,
            )
        )
        pos = 0
        entry_ts = None

    for i in range(eff_start, n):
        act = str(actions[i - 1]).upper()
        if act == "BUY" and pos == 0:
            pos = 1
            entry_px_eff = opens[i] * (1.0 + slip)
            entry_eq = cur_eq
            entry_ts = ts.iloc[i]
        elif act == "SELL" and pos == 1:
            close_position(i, opens[i], "SIGNAL")

        if pos == 1:
            in_mkt += 1
            eq[i] = max(_MIN_EQUITY_FLOOR, entry_eq * (closes[i] / entry_px_eff) * (1.0 - fee))
        else:
            eq[i] = cur_eq

    if pos == 1:
        close_position(n - 1, closes[n - 1], "END_OF_DATA")
        eq[n - 1] = cur_eq

    eq_series = pd.Series(eq[eff_start:], index=ts.iloc[eff_start:], name=symbol)
    exposure = in_mkt / max(1, n - eff_start)
    return eq_series, trades, exposure


def compute_causal_vol_target_weights(
    returns: pd.Series,
    config: VolTargetConfig | None = None,
) -> pd.Series:
    """
    Compute strictly causal, unlevered daily portfolio weights with a rebalancing deadband.

    Day ``t`` weight uses realized volatility through day ``t - 1`` (``.shift(1)``).
    """
    cfg = config if config is not None else VolTargetConfig()
    if returns is None or returns.empty:
        raise ValueError("returns series cannot be empty")

    clean_r = pd.to_numeric(returns, errors="coerce").fillna(0.0).astype(float)
    ann_vol = (
        clean_r.rolling(window=cfg.lookback_days, min_periods=cfg.lookback_days)
        .std(ddof=1)
        .shift(1)
        .to_numpy(dtype=float)
        * math.sqrt(cfg.annual_days)
    )

    n = len(clean_r)
    weights = np.empty(n, dtype=float)
    prev_w: float | None = None

    for i in range(n):
        vol = ann_vol[i]
        if not math.isfinite(vol):
            raw_w = cfg.warmup_weight
        elif vol <= 1e-6:
            raw_w = cfg.max_weight
        else:
            raw_w = min(cfg.max_weight, max(cfg.min_weight, cfg.target_ann_vol / vol))

        if prev_w is None:
            cur_w = raw_w
        elif cfg.min_rebalance_delta == 0.0 or abs(raw_w - prev_w) >= cfg.min_rebalance_delta:
            cur_w = raw_w
        else:
            cur_w = prev_w

        weights[i] = cur_w
        prev_w = cur_w

    return pd.Series(weights, index=returns.index, name="vol_target_weight")


def apply_causal_vol_target(
    equity: pd.Series,
    config: VolTargetConfig | None = None,
    *,
    fee_pct: float = 0.10,
    slippage_pct: float = 0.05,
) -> tuple[pd.Series, pd.Series, pd.Series]:
    """
    Apply causal volatility targeting to an equity curve, charging one-way
    turnover costs ``(fee_pct + slippage_pct) / 100`` on weight changes.
    """
    cfg = config if config is not None else VolTargetConfig()
    if equity is None or equity.empty:
        raise ValueError("equity series cannot be empty")
    if not _is_real_number(fee_pct) or not (0.0 <= float(fee_pct) < 50.0):
        raise ValueError("fee_pct must be in [0.0, 50.0)")
    if not _is_real_number(slippage_pct) or not (0.0 <= float(slippage_pct) < 50.0):
        raise ValueError("slippage_pct must be in [0.0, 50.0)")

    rets = pd.to_numeric(equity, errors="coerce").pct_change().fillna(0.0).astype(float)
    weights = compute_causal_vol_target_weights(rets, cfg)

    w_arr = weights.to_numpy(dtype=float)
    r_arr = rets.to_numpy(dtype=float)
    one_way_cost = (float(fee_pct) + float(slippage_pct)) / 100.0

    turnover = np.zeros(len(r_arr), dtype=float)
    net_r = np.zeros(len(r_arr), dtype=float)
    for i in range(len(r_arr)):
        to = abs(w_arr[i] - w_arr[i - 1]) if i > 0 else 0.0
        turnover[i] = to
        net_r[i] = w_arr[i] * r_arr[i] - to * one_way_cost

    growth = np.maximum(_MIN_EQUITY_FLOOR, 1.0 + net_r)
    vt_arr = np.cumprod(growth)
    vt_arr[0] = 1.0
    vt_eq = pd.Series(vt_arr, index=equity.index, name="vol_targeted_equity")
    to_series = pd.Series(turnover, index=equity.index, name="turnover")
    return vt_eq, weights, to_series


def compute_equity_metrics(equity: pd.Series, *, annual_days: float = ANNUAL_DAYS_DEFAULT) -> EquityMetrics:
    if equity is None or len(equity) < 2:
        return EquityMetrics(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    arr = pd.to_numeric(equity, errors="coerce").to_numpy(dtype=float)
    if not np.isfinite(arr).all() or (arr <= 0.0).any():
        raise ValueError("equity series contains non-finite or non-positive values")

    rets = np.diff(arr) / arr[:-1]
    span_days = max(1.0, (equity.index[-1] - equity.index[0]).total_seconds() / 86400.0)
    years = span_days / annual_days
    total_pct = (arr[-1] / arr[0] - 1.0) * 100.0
    cagr_pct = ((arr[-1] / arr[0]) ** (1.0 / years) - 1.0) * 100.0 if years > 0.0 else 0.0
    peak = np.maximum.accumulate(arr)
    max_dd_pct = float(np.min((arr / peak - 1.0) * 100.0))
    sd = float(np.std(rets, ddof=1)) if len(rets) > 1 else 0.0
    ann_vol_pct = sd * math.sqrt(annual_days) * 100.0
    sharpe = (float(np.mean(rets)) / sd) * math.sqrt(annual_days) if sd > 1e-12 else 0.0
    calmar = (cagr_pct / abs(max_dd_pct)) if abs(max_dd_pct) > 1e-9 else 0.0
    return EquityMetrics(
        total_return_pct=float(total_pct),
        cagr_pct=float(cagr_pct),
        max_drawdown_pct=max_dd_pct,
        sharpe=float(sharpe),
        calmar=float(calmar),
        annual_volatility_pct=float(ann_vol_pct),
    )


def build_equal_weight_portfolio(equity_map: Mapping[str, pd.Series]) -> pd.Series:
    if not equity_map:
        raise ValueError("equity_map cannot be empty")
    keys = sorted(equity_map)
    joined = pd.concat([equity_map[k] for k in keys], axis=1, join="inner").sort_index()
    if joined.empty:
        raise ValueError("no overlapping dates across portfolio assets")
    daily_r = joined.pct_change().fillna(0.0).mean(axis=1)
    port = (1.0 + daily_r).cumprod()
    port.iloc[0] = 1.0
    port.name = "equal_weight_portfolio"
    return port


def _parse_asset_spec(raw: str) -> tuple[str, list[Path]]:
    if ":" not in raw:
        raise ValueError(f"invalid --asset spec {raw!r}; expected SYMBOL:PATH1[,PATH2...]")
    sym_raw, paths_raw = raw.split(":", 1)
    symbol = sym_raw.strip().upper()
    if not symbol:
        raise ValueError(f"empty symbol in --asset spec {raw!r}")
    parts = [p.strip() for p in paths_raw.split(",") if p.strip()]
    if not parts:
        raise ValueError(f"no file paths in --asset spec {raw!r}")
    paths = [Path(p) for p in parts]
    for p in paths:
        _reject_db_path(p, label="history input")
    return symbol, paths


def _load_and_validate_symbol_frame(
    symbol: str,
    paths: Sequence[Path],
    *,
    max_single_bar_jump_pct: float = 50.0,
) -> pd.DataFrame:
    chunks = [load_ohlcv_file(p, sort_timestamps=False) for p in paths]
    stitched, _ = stitch_history_chunks(chunks, allow_overlap_dedup=True)
    cleaned, quality = validate_ohlcv_frame(
        stitched,
        symbol=symbol,
        timeframe="1d",
        config=DataQualityConfig(
            max_gap_ratio=0.05,
            max_single_bar_jump_pct=float(max_single_bar_jump_pct),
        ),
    )
    if not quality.passed:
        raise ValueError(f"{symbol}: failed data quality gate: {list(quality.issues)}")
    return cleaned


def run_daily_trend_report(
    ohlcv_by_symbol: Mapping[str, pd.DataFrame],
    *,
    strategy_config: DailyTrendATRConfig | None = None,
    vol_target_config: VolTargetConfig | None = None,
    start_idx: int = DEFAULT_START_IDX,
    fee_pct: float = 0.10,
    slippage_pct: float = 0.05,
) -> DailyTrendReport:
    if not ohlcv_by_symbol:
        raise ValueError("ohlcv_by_symbol cannot be empty")

    s_cfg = strategy_config if strategy_config is not None else DailyTrendATRConfig()
    v_cfg = vol_target_config if vol_target_config is not None else VolTargetConfig()
    strategy = DailyTrendATRStrategy(s_cfg)

    syms = sorted(ohlcv_by_symbol)
    normalized: dict[str, pd.DataFrame] = {}
    for sym in syms:
        raw_df = ohlcv_by_symbol[sym]
        if raw_df is None or raw_df.empty:
            raise ValueError(f"{sym}: OHLCV dataframe cannot be empty")
        work = raw_df.copy()
        if "timestamp" not in work.columns:
            raise ValueError(f"{sym}: OHLCV dataframe missing required column 'timestamp'")
        ts = pd.to_datetime(work["timestamp"], utc=True, errors="coerce")
        if ts.isna().any():
            raise ValueError(f"{sym}: OHLCV dataframe contains invalid timestamps")
        work["timestamp"] = ts
        normalized[sym] = work.sort_values("timestamp").reset_index(drop=True)

    common_ts = set(normalized[syms[0]]["timestamp"])
    for sym in syms[1:]:
        common_ts &= set(normalized[sym]["timestamp"])
    if not common_ts:
        raise ValueError("no overlapping UTC timestamps across provided symbols")

    aligned: dict[str, pd.DataFrame] = {}
    for sym in syms:
        df = normalized[sym]
        sub = df[df["timestamp"].isin(common_ts)].sort_values("timestamp").reset_index(drop=True)
        aligned[sym] = prepare_daily_feature_frame(
            sub.loc[:, ["timestamp", "open", "high", "low", "close", "volume"]].copy()
        )

    ref_len = len(aligned[syms[0]])
    if start_idx <= 0 or start_idx >= ref_len:
        raise ValueError(f"start_idx ({start_idx}) must be in [1, {ref_len - 1}]")

    bh_eq_map: dict[str, pd.Series] = {}
    strat_eq_map: dict[str, pd.Series] = {}
    asset_summaries: list[AssetDailyTrendSummary] = []

    for sym in syms:
        df = aligned[sym]
        band_df = compute_hysteresis_bands_and_actions(df, s_cfg)
        strat_eq, trades, exposure = simulate_long_only_spot(
            sym,
            df,
            band_df["action"].tolist(),
            start_idx=start_idx,
            fee_pct=fee_pct,
            slippage_pct=slippage_pct,
            config=s_cfg,
        )
        closes_eval = df["close"].to_numpy(dtype=float)[start_idx:]
        bh_eq = pd.Series(closes_eval / closes_eval[0], index=strat_eq.index, name=sym)
        latest_sig = strategy.generate_signal(sym, df)
        last_band = band_df.iloc[-1]
        closed_n = sum(1 for t in trades if t.exit_reason != "END_OF_DATA")

        bh_eq_map[sym] = bh_eq
        strat_eq_map[sym] = strat_eq
        latest_state = "LONG" if int(last_band["state"]) == 1 else "CASH"
        latest_close = float(last_band["close"])
        latest_upper = _finite_float_scalar(last_band["upper_band"])
        latest_lower = _finite_float_scalar(last_band["lower_band"])
        dist_pct: float | None = None
        if math.isfinite(latest_close) and latest_close > 0.0:
            if latest_state == "CASH" and latest_upper is not None:
                dist_pct = ((latest_upper - latest_close) / latest_close) * 100.0
            elif latest_state == "LONG" and latest_lower is not None:
                dist_pct = ((latest_close - latest_lower) / latest_close) * 100.0

        asset_summaries.append(
            AssetDailyTrendSummary(
                symbol=sym,
                bars_total=len(df),
                bars_evaluated=len(strat_eq),
                start_date=strat_eq.index[0].strftime("%Y-%m-%d"),
                end_date=strat_eq.index[-1].strftime("%Y-%m-%d"),
                closed_trades=closed_n,
                exposure_pct=exposure * 100.0,
                buy_and_hold=compute_equity_metrics(bh_eq, annual_days=v_cfg.annual_days),
                strategy=compute_equity_metrics(strat_eq, annual_days=v_cfg.annual_days),
                latest_signal=latest_sig.action,
                latest_state=latest_state,
                latest_close=latest_close,
                latest_sma=_finite_float_scalar(last_band["sma"]),
                latest_atr=_finite_float_scalar(last_band["atr"]),
                latest_upper_band=latest_upper,
                latest_lower_band=latest_lower,
                latest_distance_to_trigger_pct=dist_pct,
                latest_reasons=list(latest_sig.reasons),
            )
        )

    port_bh = build_equal_weight_portfolio(bh_eq_map)
    port_raw = build_equal_weight_portfolio(strat_eq_map)
    port_vt, vt_weights, vt_turnover = apply_causal_vol_target(
        port_raw,
        v_cfg,
        fee_pct=fee_pct,
        slippage_pct=slippage_pct,
    )
    rebal_days = int((vt_turnover > 0.0).sum())

    return DailyTrendReport(
        generated_at_utc=datetime.now(timezone.utc).isoformat(),
        strategy_config=s_cfg,
        vol_target_config=v_cfg,
        fee_pct=float(fee_pct),
        slippage_pct=float(slippage_pct),
        start_idx=start_idx,
        window_start=port_raw.index[0].strftime("%Y-%m-%d"),
        window_end=port_raw.index[-1].strftime("%Y-%m-%d"),
        evaluated_bars=len(port_raw),
        assets=asset_summaries,
        portfolio_buy_and_hold=compute_equity_metrics(port_bh, annual_days=v_cfg.annual_days),
        portfolio_raw=compute_equity_metrics(port_raw, annual_days=v_cfg.annual_days),
        portfolio_vol_targeted=compute_equity_metrics(port_vt, annual_days=v_cfg.annual_days),
        vol_target_avg_weight_pct=float(vt_weights.mean() * 100.0),
        vol_target_latest_weight_pct=float(vt_weights.iloc[-1] * 100.0),
        vol_target_rebalance_days=rebal_days,
        vol_target_total_turnover=float(vt_turnover.sum()),
    )


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.daily_trend_atr",
        description="ATLAS offline LONG_ONLY daily SMA+ATR hysteresis research report CLI.",
    )
    parser.add_argument(
        "--asset",
        action="append",
        required=True,
        help="SYMBOL:PATH1[,PATH2...] pointing to local daily CSV/JSON files (DB paths rejected).",
    )
    parser.add_argument("--sma-window", type=int, default=50)
    parser.add_argument("--atr-period", type=int, default=14)
    parser.add_argument("--hysteresis-atr-k", type=float, default=0.5)
    parser.add_argument("--start-idx", type=int, default=DEFAULT_START_IDX)
    parser.add_argument("--fee-pct", type=float, default=0.10)
    parser.add_argument("--slippage-pct", type=float, default=0.05)
    parser.add_argument("--target-ann-vol", type=float, default=0.20)
    parser.add_argument("--vol-lookback", type=int, default=30)
    parser.add_argument("--min-rebalance-delta", type=float, default=0.05)
    parser.add_argument("--max-single-bar-jump-pct", type=float, default=50.0)
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--output", default=None, help="Optional .md/.json output file (DB paths rejected).")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_cli_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    ohlcv_by_symbol: dict[str, pd.DataFrame] = {}
    for raw_spec in args.asset:
        symbol, paths = _parse_asset_spec(raw_spec)
        if symbol in ohlcv_by_symbol:
            raise ValueError(f"duplicate symbol in --asset arguments: {symbol}")
        ohlcv_by_symbol[symbol] = _load_and_validate_symbol_frame(
            symbol,
            paths,
            max_single_bar_jump_pct=args.max_single_bar_jump_pct,
        )

    s_cfg = DailyTrendATRConfig(
        sma_window=args.sma_window,
        atr_period=args.atr_period,
        hysteresis_atr_k=args.hysteresis_atr_k,
        long_only=True,
    )
    v_cfg = VolTargetConfig(
        target_ann_vol=args.target_ann_vol,
        lookback_days=args.vol_lookback,
        min_rebalance_delta=args.min_rebalance_delta,
    )
    report = run_daily_trend_report(
        ohlcv_by_symbol,
        strategy_config=s_cfg,
        vol_target_config=v_cfg,
        start_idx=args.start_idx,
        fee_pct=args.fee_pct,
        slippage_pct=args.slippage_pct,
    )
    rendered = (
        json.dumps(report.to_dict(), indent=2, allow_nan=False)
        if args.format == "json"
        else report.format_markdown()
    )

    if args.output:
        out_path = Path(args.output)
        _reject_db_path(out_path, label="output")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")

    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))