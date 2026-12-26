"""Causal regime-aware backtesting helpers.

Regimes are computed from trailing OHLCV only. A signal at bar t may use
regime[t], while a trade filled at bar t+1 is attributed to regime[t].
This module is research-only and does not change execution or risk policy.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any, Callable

import numpy as np
import pandas as pd

from app.analysis.backtest import BacktestEngine, BacktestResult, BacktestTrade
from app.analysis.strategy import Signal


MIN_REGIME_BARS = 60


@dataclass(frozen=True, slots=True)
class CandleRegime:
    trend: str
    volatility: str

    @property
    def key(self) -> str:
        return f"{self.trend}_{self.volatility}"


@dataclass(slots=True)
class RegimeTradeMetrics:
    regime: str
    trades: int
    wins: int
    losses: int
    win_rate_pct: float
    net_return_pct: float
    max_drawdown_pct: float
    profit_factor: float | None
    expectancy_pct: float
    average_trade_pct: float
    fees_paid: float
    slippage_paid: float
    sample_sufficient: bool
    profit_factor_unbounded: bool


@dataclass(slots=True)
class RegimeBacktestReport:
    symbol: str
    baseline: dict[str, Any]
    regime_aware: dict[str, Any]
    regime_attribution: list[dict[str, Any]]
    methodology: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def classify_candle_regime(frame: pd.DataFrame, *, min_bars: int = MIN_REGIME_BARS) -> CandleRegime:
    """Classify the last row using only the supplied trailing frame."""
    required = {"open", "high", "low", "close", "volume"}
    missing = required - set(frame.columns)
    if missing:
        raise ValueError(f"OHLCV frame missing columns: {sorted(missing)}")
    if len(frame) < min_bars:
        return CandleRegime("UNKNOWN", "UNKNOWN")

    work = frame.tail(max(min_bars, 120))
    try:
        values = work[["open", "high", "low", "close", "volume"]].to_numpy(dtype=float, copy=False)
    except (TypeError, ValueError):
        return CandleRegime("UNKNOWN", "UNKNOWN")
    if not np.isfinite(values).all():
        return CandleRegime("UNKNOWN", "UNKNOWN")
    opens, highs, lows, closes, _volumes = values.T
    if (values[:, :4] <= 0).any():
        return CandleRegime("UNKNOWN", "UNKNOWN")
    if (highs < np.maximum.reduce((opens, closes, lows))).any():
        return CandleRegime("UNKNOWN", "UNKNOWN")
    if (lows > np.minimum.reduce((opens, closes, highs))).any():
        return CandleRegime("UNKNOWN", "UNKNOWN")

    close = float(closes[-1])
    sma20 = float(np.mean(closes[-20:]))
    sma50 = float(np.mean(closes[-50:]))
    ret20 = (close / float(closes[-21]) - 1.0) * 100.0
    if ret20 >= 1.5 and close > sma20 and sma20 >= sma50:
        trend = "BULLISH"
    elif ret20 <= -1.5 and close < sma20 and sma20 <= sma50:
        trend = "BEARISH"
    elif abs(ret20) < 1.5 and abs((sma20 / sma50 - 1.0) * 100.0) < 1.0:
        trend = "RANGE"
    else:
        trend = "MIXED"

    ranges = (highs - lows) / closes * 100.0
    recent = float(np.median(ranges[-14:]))
    baseline = float(np.median(ranges[-60:-14]))
    ratio = recent / baseline if baseline > 0 else 1.0
    volatility = "HIGH" if ratio >= 1.7 else "LOW" if ratio <= 0.65 else "NORMAL"
    return CandleRegime(trend, volatility)


def classify_regime_series(features: pd.DataFrame) -> list[CandleRegime]:
    """Return one strictly causal regime label per row; early rows are UNKNOWN."""
    labels: list[CandleRegime] = []
    for end in range(1, len(features) + 1):
        labels.append(classify_candle_regime(features.iloc[:end]))
    return labels


class RegimeAwareStrategy:
    """Directional gate: longs only in bullish, shorts only in bearish regimes."""

    def __init__(self, base_strategy: Any) -> None:
        self.base_strategy = base_strategy

    def generate_signal(self, symbol: str, features: pd.DataFrame) -> Signal:
        signal = self.base_strategy.generate_signal(symbol=symbol, features=features)
        regime = classify_candle_regime(features)
        allowed = (
            signal.action == "BUY" and regime.trend == "BULLISH"
        ) or (
            signal.action == "SELL" and regime.trend == "BEARISH"
        )
        if signal.action in ("BUY", "SELL") and not allowed:
            return Signal(
                symbol=symbol,
                action="HOLD",
                score=signal.score,
                confidence=signal.confidence,
                reasons=[*signal.reasons, f"Blocked by causal regime gate: {regime.key}"],
            )
        return Signal(
            symbol=signal.symbol,
            action=signal.action,
            score=signal.score,
            confidence=signal.confidence,
            reasons=[*signal.reasons, f"Regime gate: {regime.key}"],
        )


def _cost_breakdown(
    trades: list[BacktestTrade], initial_capital: float, fee_pct: float, slippage_pct: float
) -> dict[int, tuple[float, float]]:
    """Estimate dollar fees/slippage using the engine's exact per-trade PnL convention."""
    fee_rate = float(fee_pct) / 100.0
    slip = float(slippage_pct) / 100.0
    if slip >= 1.0:
        raise ValueError("slippage_pct must be below 100 for cost attribution")
    capital = float(initial_capital)
    costs: dict[int, tuple[float, float]] = {}
    for trade in trades:
        if trade.side == "LONG":
            raw_entry = trade.entry_price / (1.0 + slip)
            raw_exit = trade.exit_price / (1.0 - slip)
            gross_raw = (raw_exit - raw_entry) / raw_entry
            gross_effective = (trade.exit_price - trade.entry_price) / trade.entry_price
        else:
            raw_entry = trade.entry_price / (1.0 - slip)
            raw_exit = trade.exit_price / (1.0 + slip)
            gross_raw = (raw_entry - raw_exit) / raw_entry
            gross_effective = (trade.entry_price - trade.exit_price) / trade.entry_price
        fee_amount = capital * (2.0 * fee_rate)
        slippage_amount = capital * max(0.0, gross_raw - gross_effective)
        costs[id(trade)] = (fee_amount, slippage_amount)
        capital += trade.pnl_amount
    return costs


def _result_summary(
    result: BacktestResult, *, fee_pct: float, slippage_pct: float
) -> dict[str, Any]:
    costs = _cost_breakdown(result.trades, result.initial_capital, fee_pct, slippage_pct)
    return {
        "initial_capital": result.initial_capital,
        "final_capital": result.final_capital,
        "total_return_pct": result.total_return_pct,
        "total_trades": result.total_trades,
        "winning_trades": result.winning_trades,
        "losing_trades": result.losing_trades,
        "win_rate_pct": result.win_rate_pct,
        "max_drawdown_pct": result.max_drawdown_pct,
        "profit_factor": result.profit_factor if math.isfinite(result.profit_factor) else None,
        "expectancy_pct": result.expectancy_pct,
        "average_trade_pct": result.average_trade_pct,
        "fees_paid": sum(item[0] for item in costs.values()),
        "slippage_paid": sum(item[1] for item in costs.values()),
    }


def _trade_regime(trade: BacktestTrade, features: pd.DataFrame, labels: list[CandleRegime]) -> str:
    """Use the signal candle immediately before next-open entry, never entry-bar close."""
    stamps = features["timestamp"].tolist()
    try:
        entry_index = stamps.index(trade.entry_time)
    except ValueError:
        parsed = pd.to_datetime(features["timestamp"], utc=True, errors="coerce")
        target = pd.to_datetime(trade.entry_time, utc=True, errors="coerce")
        matches = [i for i, stamp in enumerate(parsed) if stamp == target]
        if not matches:
            return "UNKNOWN"
        entry_index = matches[0]
    decision_index = max(0, entry_index - 1)
    return labels[decision_index].key


def _segment_metrics(
    regime: str,
    trades: list[BacktestTrade],
    *,
    min_trades: int,
    costs: dict[int, tuple[float, float]],
) -> RegimeTradeMetrics:
    pnls = [float(t.pnl_pct) for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    factor = gross_win / gross_loss if gross_loss > 0 else None
    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    for pnl in pnls:
        equity *= max(1e-12, 1.0 + pnl / 100.0)
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak * 100.0)
    net_return = (equity - 1.0) * 100.0
    expectancy = sum(pnls) / len(pnls) if pnls else 0.0
    return RegimeTradeMetrics(
        regime=regime, trades=len(pnls), wins=len(wins), losses=len(losses),
        win_rate_pct=(len(wins) / len(pnls) * 100.0) if pnls else 0.0,
        net_return_pct=net_return, max_drawdown_pct=max_dd,
        profit_factor=factor, expectancy_pct=expectancy,
        average_trade_pct=expectancy,
        fees_paid=sum(costs.get(id(trade), (0.0, 0.0))[0] for trade in trades),
        slippage_paid=sum(costs.get(id(trade), (0.0, 0.0))[1] for trade in trades),
        sample_sufficient=len(pnls) >= min_trades,
        profit_factor_unbounded=bool(wins) and gross_loss == 0.0,
    )


def run_regime_aware_backtest(
    symbol: str,
    features: pd.DataFrame,
    strategy_factory: Callable[[], Any],
    *,
    min_segment_trades: int = 5,
    **engine_options: Any,
) -> RegimeBacktestReport:
    """Run baseline and regime-gated variants on identical data and costs."""
    if not callable(strategy_factory):
        raise TypeError("strategy_factory must be callable")
    if min_segment_trades < 1:
        raise ValueError("min_segment_trades must be at least 1")
    if "timestamp" not in features.columns:
        raise ValueError("features must include timestamp")
    if features["timestamp"].duplicated().any():
        raise ValueError("features timestamps must be unique")
    ordered = features.copy()
    ordered["timestamp"] = pd.to_datetime(ordered["timestamp"], utc=True, errors="coerce")
    if ordered["timestamp"].isna().any():
        raise ValueError("features timestamps must be valid and UTC-convertible")
    if ordered["timestamp"].duplicated().any():
        raise ValueError("features timestamps must be unique after UTC normalization")
    ordered = ordered.sort_values("timestamp").reset_index(drop=True)
    labels = classify_regime_series(ordered)

    baseline = BacktestEngine(strategy=strategy_factory(), **engine_options).run(symbol, ordered)
    gated = BacktestEngine(
        strategy=RegimeAwareStrategy(strategy_factory()), **engine_options
    ).run(symbol, ordered)

    fee_pct = float(engine_options.get("fee_pct", 0.10))
    slippage_pct = float(engine_options.get("slippage_pct", 0.05))
    baseline_summary = _result_summary(baseline, fee_pct=fee_pct, slippage_pct=slippage_pct)
    gated_summary = _result_summary(gated, fee_pct=fee_pct, slippage_pct=slippage_pct)
    gated_costs = _cost_breakdown(gated.trades, gated.initial_capital, fee_pct, slippage_pct)

    buckets: dict[str, list[BacktestTrade]] = {}
    for trade in gated.trades:
        buckets.setdefault(_trade_regime(trade, ordered, labels), []).append(trade)
    attribution = [
        asdict(_segment_metrics(
            key, buckets[key], min_trades=min_segment_trades, costs=gated_costs
        ))
        for key in sorted(buckets)
    ]
    return RegimeBacktestReport(
        symbol=symbol,
        baseline=baseline_summary,
        regime_aware=gated_summary,
        regime_attribution=attribution,
        methodology={
            "mode": "research_only",
            "regime_minimum_bars": MIN_REGIME_BARS,
            "signal_timing": "closed candle t; fill at candle t+1 open",
            "trade_regime_attribution": "regime at decision candle t, not entry candle t+1",
            "regime_gate": "BUY only in BULLISH; SELL only in BEARISH; all other regimes abstain",
            "costs": {
                "fee_pct_per_side": engine_options.get("fee_pct", 0.10),
                "slippage_pct_per_side": engine_options.get("slippage_pct", 0.05),
                "included_in_trade_pnl": True,
            },
            "limitations": [
                "Regime attribution is based on the entry decision regime; it is not a full bar-by-bar regime decomposition.",
                "Segment metrics are descriptive and should not be used when sample_sufficient is false.",
                "No parameter optimization, random split, live order routing, or risk-policy changes are performed.",
            ],
        },
    )


class _AfterCutoffStrategy:
    def __init__(self, base_strategy: Any, cutoff: pd.Timestamp) -> None:
        self.base_strategy = base_strategy
        self.cutoff = cutoff

    def generate_signal(self, symbol: str, features: pd.DataFrame) -> Signal:
        stamp = pd.to_datetime(features.iloc[-1]["timestamp"], utc=True, errors="coerce")
        if pd.isna(stamp) or stamp < self.cutoff:
            return Signal(symbol, "HOLD", 0.0, 0.0, ["Chronological holdout warm-up"])
        return self.base_strategy.generate_signal(symbol=symbol, features=features)


def run_chronological_holdout(
    symbol: str,
    features: pd.DataFrame,
    strategy_factory: Callable[[], Any],
    *,
    train_fraction: float = 0.70,
    **engine_options: Any,
) -> dict[str, Any]:
    """Evaluate fixed strategies only after a chronological cutoff.

    The earlier partition is warm-up/development history, not shuffled.
    No fitting or parameter selection is performed by this helper.
    """
    if not 0.50 <= train_fraction <= 0.90:
        raise ValueError("train_fraction must be between 0.50 and 0.90")
    if len(features) < MIN_REGIME_BARS + 3:
        raise ValueError(f"at least {MIN_REGIME_BARS + 3} rows are required")
    if "timestamp" not in features.columns:
        raise ValueError("features must include timestamp")
    ordered = features.copy()
    ordered["timestamp"] = pd.to_datetime(ordered["timestamp"], utc=True, errors="coerce")
    if ordered["timestamp"].isna().any() or ordered["timestamp"].duplicated().any():
        raise ValueError("timestamps must be valid and unique")
    ordered = ordered.sort_values("timestamp").reset_index(drop=True)
    split_index = int(len(ordered) * train_fraction)
    if split_index < MIN_REGIME_BARS or split_index >= len(ordered) - 1:
        raise ValueError("chronological split leaves too little history or holdout data")
    cutoff = ordered.iloc[split_index]["timestamp"]

    baseline_strategy = _AfterCutoffStrategy(strategy_factory(), cutoff)
    regime_strategy = _AfterCutoffStrategy(RegimeAwareStrategy(strategy_factory()), cutoff)
    baseline = BacktestEngine(strategy=baseline_strategy, **engine_options).run(symbol, ordered)
    gated = BacktestEngine(strategy=regime_strategy, **engine_options).run(symbol, ordered)
    return {
        "symbol": symbol,
        "split_method": "chronological",
        "train_fraction": train_fraction,
        "cutoff_timestamp": cutoff.isoformat(),
        "holdout_start": ordered.iloc[split_index]["timestamp"].isoformat(),
        "holdout_end": ordered.iloc[-1]["timestamp"].isoformat(),
        "baseline": _result_summary(
            baseline,
            fee_pct=float(engine_options.get("fee_pct", 0.10)),
            slippage_pct=float(engine_options.get("slippage_pct", 0.05)),
        ),
        "regime_aware": _result_summary(
            gated,
            fee_pct=float(engine_options.get("fee_pct", 0.10)),
            slippage_pct=float(engine_options.get("slippage_pct", 0.05)),
        ),
        "research_only": True,
        "note": "The pre-cutoff partition is used only as indicator/regime warm-up. No random split or parameter fitting occurs.",
    }


def run_expanding_walk_forward(
    symbol: str,
    features: pd.DataFrame,
    strategy_factory: Callable[[], Any],
    *,
    folds: int = 3,
    initial_train_fraction: float = 0.55,
    warmup_bars: int = 120,
    **engine_options: Any,
) -> dict[str, Any]:
    """Evaluate fixed baseline/gated strategies across disjoint expanding OOS folds.

    Each fold receives only its own OOS decision interval plus preceding
    historical candles for causal indicator/regime warm-up. The strategy
    is forced to HOLD before that fold's OOS cutoff. Test intervals do
    not overlap and no parameters are fitted on any test interval.
    """
    if not callable(strategy_factory):
        raise TypeError("strategy_factory must be callable")
    if not isinstance(folds, int) or isinstance(folds, bool) or not 2 <= folds <= 5:
        raise ValueError("folds must be an integer between 2 and 5")
    if not 0.50 <= initial_train_fraction <= 0.80:
        raise ValueError("initial_train_fraction must be between 0.50 and 0.80")
    if not isinstance(warmup_bars, int) or isinstance(warmup_bars, bool) or warmup_bars < MIN_REGIME_BARS:
        raise ValueError(f"warmup_bars must be an integer >= {MIN_REGIME_BARS}")
    if "timestamp" not in features.columns:
        raise ValueError("features must include timestamp")
    ordered = features.copy()
    ordered["timestamp"] = pd.to_datetime(ordered["timestamp"], utc=True, errors="coerce")
    if ordered["timestamp"].isna().any() or ordered["timestamp"].duplicated().any():
        raise ValueError("timestamps must be valid and unique")
    ordered = ordered.sort_values("timestamp").reset_index(drop=True)

    n = len(ordered)
    first_test = int(n * initial_train_fraction)
    test_width = (n - first_test) / folds
    if first_test < MIN_REGIME_BARS or test_width < 3:
        raise ValueError("insufficient data for requested expanding walk-forward folds")

    fold_results: list[dict[str, Any]] = []
    for fold_index in range(folds):
        test_start = first_test + int(fold_index * test_width)
        test_end = n if fold_index == folds - 1 else first_test + int((fold_index + 1) * test_width)
        if test_end - test_start < 3:
            raise ValueError("walk-forward fold is too short")
        window_start = max(0, test_start - warmup_bars)
        window = ordered.iloc[window_start:test_end].reset_index(drop=True)
        cutoff = ordered.iloc[test_start]["timestamp"]

        baseline = BacktestEngine(
            strategy=_AfterCutoffStrategy(strategy_factory(), cutoff),
            **engine_options,
        ).run(symbol, window)
        gated = BacktestEngine(
            strategy=_AfterCutoffStrategy(RegimeAwareStrategy(strategy_factory()), cutoff),
            **engine_options,
        ).run(symbol, window)

        fee_pct = float(engine_options.get("fee_pct", 0.10))
        slippage_pct = float(engine_options.get("slippage_pct", 0.05))
        fold_results.append({
            "fold": fold_index + 1,
            "warmup_start": ordered.iloc[window_start]["timestamp"].isoformat(),
            "oos_start": ordered.iloc[test_start]["timestamp"].isoformat(),
            "oos_end": ordered.iloc[test_end - 1]["timestamp"].isoformat(),
            "oos_bars": test_end - test_start,
            "baseline": _result_summary(baseline, fee_pct=fee_pct, slippage_pct=slippage_pct),
            "regime_aware": _result_summary(gated, fee_pct=fee_pct, slippage_pct=slippage_pct),
        })

    baseline_returns = [item["baseline"]["total_return_pct"] for item in fold_results]
    gated_returns = [item["regime_aware"]["total_return_pct"] for item in fold_results]
    baseline_drawdowns = [item["baseline"]["max_drawdown_pct"] for item in fold_results]
    gated_drawdowns = [item["regime_aware"]["max_drawdown_pct"] for item in fold_results]
    return {
        "mode": "expanding_chronological_oos",
        "folds": len(fold_results),
        "initial_train_fraction": initial_train_fraction,
        "warmup_bars": warmup_bars,
        "test_intervals_disjoint": True,
        "parameter_fitting": False,
        "baseline_median_return_pct": float(np.median(baseline_returns)),
        "regime_median_return_pct": float(np.median(gated_returns)),
        "baseline_median_drawdown_pct": float(np.median(baseline_drawdowns)),
        "regime_median_drawdown_pct": float(np.median(gated_drawdowns)),
        "regime_better_return_folds": sum(g > b for b, g in zip(baseline_returns, gated_returns)),
        "regime_better_drawdown_folds": sum(g < b for b, g in zip(baseline_drawdowns, gated_drawdowns)),
        "fold_results": fold_results,
        "research_only": True,
        "trading_enabled": False,
    }
