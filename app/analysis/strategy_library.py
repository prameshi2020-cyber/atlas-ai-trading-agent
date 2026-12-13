"""
Deterministic quantitative strategy library and multi-strategy research
tournament runner for ATLAS.

Architecture guarantees:
- Strictly causal: every strategy inspects only ``features.iloc[:]`` up to
  the current closed bar (``iloc[-1]``) and never reads future bars.
- Fail-closed on incomplete data: missing columns, NaN/inf indicator values,
  or non-positive prices always return ``HOLD`` with an explicit reason rather
  than fabricating directional signals.
- Read-only research boundary: never imports ``app.trading``, ``app.risk``,
  or ``app.strategy``, and never mutates ``data/atlas.db``.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
import math
from typing import Any

import pandas as pd

from app.agents.candidate_selector import SelectionProvider
from app.analysis.evaluation import StrategyEvaluationPolicy
from app.analysis.indicators import calculate_indicators, drop_warmup_rows
from app.analysis.ranking import RankingPolicy
from app.analysis.research import (
    BacktestConfig,
    DatasetDescriptor,
    ResearchCandidate,
    ResearchPipeline,
    ResearchRequest,
    StrategyFactory,
    default_strategy_factories,
)
from app.analysis.research_gate import (
    DataQualityConfig,
    DataQualityReport,
    ResearchGateOutcome,
    candles_to_frame,
    validate_ohlcv_frame,
)
from app.analysis.strategy import Action, Signal
from app.analysis.walk_forward import WalkForwardConfig
from app.database.models import load_candles
from app.decision.engine import DecisionEngine
from app.decision.policy import DeploymentPolicy


def _is_finite(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return math.isfinite(float(value))
    return False


def _finite_float(row: pd.Series, column: str) -> float | None:
    if column not in row.index:
        return None
    raw = row[column]
    if pd.isna(raw):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _hold(symbol: str, reason: str) -> Signal:
    return Signal(
        symbol=symbol,
        action="HOLD",
        score=0.0,
        confidence=0.0,
        reasons=[reason],
    )


# ---------------------------------------------------------------------------
# Strategy 1: Donchian Trend Breakout with EMA Alignment & Volatility Guard
# ---------------------------------------------------------------------------


class TrendBreakoutStrategy:
    """
    Causal channel-breakout strategy aligned with trend and momentum.

    Enters LONG when the current close breaks above the prior ``lookback``
    bars' highest high with bullish EMA/MACD alignment (and optional volume
    confirmation); enters SHORT on the symmetric downside breakdown.
    Stays FLAT when volatility exceeds ``max_volatility_pct`` or data is
    incomplete.
    """

    def __init__(
        self,
        *,
        lookback: int = 12,
        min_volume_ratio: float = 0.0,
        max_volatility_pct: float = 5.0,
        require_sma50_alignment: bool = True,
    ) -> None:
        if isinstance(lookback, bool) or not isinstance(lookback, int) or lookback < 2:
            raise ValueError("lookback must be an integer >= 2")
        if not _is_finite(min_volume_ratio) or float(min_volume_ratio) < 0.0:
            raise ValueError("min_volume_ratio must be finite and >= 0")
        if not _is_finite(max_volatility_pct) or float(max_volatility_pct) <= 0.0:
            raise ValueError("max_volatility_pct must be finite and > 0")
        if not isinstance(require_sma50_alignment, bool):
            raise TypeError("require_sma50_alignment must be a bool")

        self.lookback = lookback
        self.min_volume_ratio = float(min_volume_ratio)
        self.max_volatility_pct = float(max_volatility_pct)
        self.require_sma50_alignment = require_sma50_alignment

    def generate_signal(self, symbol: str, features: pd.DataFrame) -> Signal:
        if features is None or features.empty:
            raise ValueError("Feature dataframe is empty")
        if len(features) < self.lookback + 1:
            return _hold(symbol, f"insufficient lookback bars ({len(features)} < {self.lookback + 1})")

        for required_col in ("close", "high", "low"):
            if required_col not in features.columns:
                return _hold(symbol, f"missing required column {required_col!r}")

        row = features.iloc[-1]
        close = _finite_float(row, "close")
        ema_9 = _finite_float(row, "ema_9")
        ema_21 = _finite_float(row, "ema_21")
        macd_hist = _finite_float(row, "macd_histogram")
        price_vs_sma50 = _finite_float(row, "price_vs_sma50")
        atr_14 = _finite_float(row, "atr_14")

        if (
            close is None
            or close <= 0.0
            or ema_9 is None
            or ema_21 is None
            or macd_hist is None
            or price_vs_sma50 is None
            or atr_14 is None
            or atr_14 <= 0.0
        ):
            return _hold(symbol, "incomplete or non-finite indicators")

        vol_20 = _finite_float(row, "volatility_20")
        if vol_20 is not None and vol_20 > self.max_volatility_pct:
            return _hold(symbol, f"volatility {vol_20:.2f}% exceeds breakout limit {self.max_volatility_pct:.2f}%")

        if self.min_volume_ratio > 0.0:
            vol_ratio = _finite_float(row, "volume_ratio")
            if vol_ratio is None or vol_ratio < self.min_volume_ratio:
                return _hold(symbol, "volume confirmation below threshold")

        prior = features.iloc[-(self.lookback + 1) : -1]
        channel_high = float(prior["high"].max())
        channel_low = float(prior["low"].min())
        if not (math.isfinite(channel_high) and math.isfinite(channel_low)):
            return _hold(symbol, "non-finite channel bounds")

        bull_aligned = (
            ema_9 > ema_21
            and macd_hist > 0.0
            and (not self.require_sma50_alignment or price_vs_sma50 > 0.0)
        )
        bear_aligned = (
            ema_9 < ema_21
            and macd_hist < 0.0
            and (not self.require_sma50_alignment or price_vs_sma50 < 0.0)
        )

        if close > channel_high and bull_aligned:
            margin = min(1.0, (close - channel_high) / atr_14)
            score = round(min(1.0, 0.65 + 0.35 * margin), 4)
            return Signal(
                symbol=symbol,
                action="BUY",
                score=score,
                confidence=score,
                reasons=[
                    f"Close broke above {self.lookback}-bar high ({channel_high:.4f})",
                    "EMA9 > EMA21 and MACD histogram positive",
                ],
            )

        if close < channel_low and bear_aligned:
            margin = min(1.0, (channel_low - close) / atr_14)
            score = round(-min(1.0, 0.65 + 0.35 * margin), 4)
            return Signal(
                symbol=symbol,
                action="SELL",
                score=score,
                confidence=abs(score),
                reasons=[
                    f"Close broke below {self.lookback}-bar low ({channel_low:.4f})",
                    "EMA9 < EMA21 and MACD histogram negative",
                ],
            )

        return _hold(symbol, "price inside breakout channel or trend unaligned")


# ---------------------------------------------------------------------------
# Strategy 2: Bollinger + RSI Mean Reversion with Runaway-Trend Guard
# ---------------------------------------------------------------------------


class MeanReversionStrategy:
    """
    Causal mean-reversion strategy for ranging or mildly oscillating markets.

    Buys oversold Bollinger/RSI extremes and sells overbought extremes,
    while refusing to fade runaway trends where ``abs(price_vs_sma50)``
    exceeds ``max_trend_distance_pct``.
    """

    def __init__(
        self,
        *,
        rsi_oversold: float = 32.0,
        rsi_overbought: float = 68.0,
        bb_low_threshold: float = 0.15,
        bb_high_threshold: float = 0.85,
        max_trend_distance_pct: float = 2.5,
    ) -> None:
        if not _is_finite(rsi_oversold) or not 0.0 < float(rsi_oversold) < 50.0:
            raise ValueError("rsi_oversold must be within (0, 50)")
        if not _is_finite(rsi_overbought) or not 50.0 < float(rsi_overbought) < 100.0:
            raise ValueError("rsi_overbought must be within (50, 100)")
        if not _is_finite(bb_low_threshold) or float(bb_low_threshold) > 0.5:
            raise ValueError("bb_low_threshold must be finite and <= 0.5")
        if not _is_finite(bb_high_threshold) or float(bb_high_threshold) < 0.5:
            raise ValueError("bb_high_threshold must be finite and >= 0.5")
        if not _is_finite(max_trend_distance_pct) or float(max_trend_distance_pct) <= 0.0:
            raise ValueError("max_trend_distance_pct must be finite and > 0")

        self.rsi_oversold = float(rsi_oversold)
        self.rsi_overbought = float(rsi_overbought)
        self.bb_low_threshold = float(bb_low_threshold)
        self.bb_high_threshold = float(bb_high_threshold)
        self.max_trend_distance_pct = float(max_trend_distance_pct)

    def generate_signal(self, symbol: str, features: pd.DataFrame) -> Signal:
        if features is None or features.empty:
            raise ValueError("Feature dataframe is empty")

        row = features.iloc[-1]
        rsi = _finite_float(row, "rsi_14")
        bb_pos = _finite_float(row, "bb_position")
        price_vs_sma50 = _finite_float(row, "price_vs_sma50")

        if rsi is None or bb_pos is None or price_vs_sma50 is None:
            return _hold(symbol, "incomplete mean-reversion indicators")

        if abs(price_vs_sma50) > self.max_trend_distance_pct:
            return _hold(
                symbol,
                f"trend stretch {price_vs_sma50:.2f}% exceeds mean-reversion guard",
            )

        if rsi <= self.rsi_oversold and bb_pos <= self.bb_low_threshold:
            intensity = min(1.0, (self.rsi_oversold - rsi) / max(self.rsi_oversold, 1.0))
            score = round(min(1.0, 0.65 + 0.35 * intensity), 4)
            return Signal(
                symbol=symbol,
                action="BUY",
                score=score,
                confidence=score,
                reasons=[
                    f"RSI oversold ({rsi:.1f} <= {self.rsi_oversold:.1f})",
                    f"Bollinger position stretched low ({bb_pos:.2f})",
                ],
            )

        if rsi >= self.rsi_overbought and bb_pos >= self.bb_high_threshold:
            intensity = min(1.0, (rsi - self.rsi_overbought) / max(100.0 - self.rsi_overbought, 1.0))
            score = round(-min(1.0, 0.65 + 0.35 * intensity), 4)
            return Signal(
                symbol=symbol,
                action="SELL",
                score=score,
                confidence=abs(score),
                reasons=[
                    f"RSI overbought ({rsi:.1f} >= {self.rsi_overbought:.1f})",
                    f"Bollinger position stretched high ({bb_pos:.2f})",
                ],
            )

        return _hold(symbol, "no mean-reversion extreme")


# ---------------------------------------------------------------------------
# Strategy 3: Trend-Aligned Momentum Pullback
# ---------------------------------------------------------------------------


class MomentumPullbackStrategy:
    """
    Causal pullback strategy that joins established trends without chasing
    overbought/oversold extremes.

    Requires EMA spread, SMA50 trend alignment, 20-bar momentum, and MACD
    histogram agreement while RSI sits in a constructive pullback zone.
    """

    def __init__(
        self,
        *,
        long_rsi_min: float = 40.0,
        long_rsi_max: float = 58.0,
        short_rsi_min: float = 42.0,
        short_rsi_max: float = 60.0,
        min_ema_spread_pct: float = 0.05,
        min_momentum_20_pct: float = 0.0,
    ) -> None:
        if not (_is_finite(long_rsi_min) and _is_finite(long_rsi_max)):
            raise ValueError("long RSI bounds must be finite")
        if not 0.0 < float(long_rsi_min) < float(long_rsi_max) < 100.0:
            raise ValueError("long_rsi_min must be < long_rsi_max within (0, 100)")
        if not (_is_finite(short_rsi_min) and _is_finite(short_rsi_max)):
            raise ValueError("short RSI bounds must be finite")
        if not 0.0 < float(short_rsi_min) < float(short_rsi_max) < 100.0:
            raise ValueError("short_rsi_min must be < short_rsi_max within (0, 100)")
        if not _is_finite(min_ema_spread_pct) or float(min_ema_spread_pct) < 0.0:
            raise ValueError("min_ema_spread_pct must be finite and >= 0")
        if not _is_finite(min_momentum_20_pct) or float(min_momentum_20_pct) < 0.0:
            raise ValueError("min_momentum_20_pct must be finite and >= 0")

        self.long_rsi_min = float(long_rsi_min)
        self.long_rsi_max = float(long_rsi_max)
        self.short_rsi_min = float(short_rsi_min)
        self.short_rsi_max = float(short_rsi_max)
        self.min_ema_spread_pct = float(min_ema_spread_pct)
        self.min_momentum_20_pct = float(min_momentum_20_pct)

    def generate_signal(self, symbol: str, features: pd.DataFrame) -> Signal:
        if features is None or features.empty:
            raise ValueError("Feature dataframe is empty")

        row = features.iloc[-1]
        close = _finite_float(row, "close")
        ema_9 = _finite_float(row, "ema_9")
        ema_21 = _finite_float(row, "ema_21")
        rsi = _finite_float(row, "rsi_14")
        macd_hist = _finite_float(row, "macd_histogram")
        price_vs_sma50 = _finite_float(row, "price_vs_sma50")
        momentum_20 = _finite_float(row, "momentum_20")

        if (
            close is None
            or close <= 0.0
            or ema_9 is None
            or ema_21 is None
            or rsi is None
            or macd_hist is None
            or price_vs_sma50 is None
            or momentum_20 is None
        ):
            return _hold(symbol, "incomplete momentum-pullback indicators")

        ema_spread_pct = ((ema_9 - ema_21) / close) * 100.0

        if (
            ema_spread_pct >= self.min_ema_spread_pct
            and price_vs_sma50 > 0.0
            and momentum_20 >= self.min_momentum_20_pct
            and macd_hist > 0.0
            and self.long_rsi_min <= rsi <= self.long_rsi_max
        ):
            strength = min(1.0, ema_spread_pct / max(self.min_ema_spread_pct * 4.0, 0.2))
            score = round(min(1.0, 0.65 + 0.35 * strength), 4)
            return Signal(
                symbol=symbol,
                action="BUY",
                score=score,
                confidence=score,
                reasons=[
                    f"Bullish EMA spread ({ema_spread_pct:.3f}%) above SMA50",
                    f"Constructive pullback RSI ({rsi:.1f}) with positive MACD",
                ],
            )

        if (
            ema_spread_pct <= -self.min_ema_spread_pct
            and price_vs_sma50 < 0.0
            and momentum_20 <= -self.min_momentum_20_pct
            and macd_hist < 0.0
            and self.short_rsi_min <= rsi <= self.short_rsi_max
        ):
            strength = min(1.0, abs(ema_spread_pct) / max(self.min_ema_spread_pct * 4.0, 0.2))
            score = round(-min(1.0, 0.65 + 0.35 * strength), 4)
            return Signal(
                symbol=symbol,
                action="SELL",
                score=score,
                confidence=abs(score),
                reasons=[
                    f"Bearish EMA spread ({ema_spread_pct:.3f}%) below SMA50",
                    f"Constructive pullback RSI ({rsi:.1f}) with negative MACD",
                ],
            )

        return _hold(symbol, "momentum pullback criteria not met")


# ---------------------------------------------------------------------------
# Strategy registry & deterministic candidate suite
# ---------------------------------------------------------------------------


def research_strategy_factories() -> dict[str, StrategyFactory]:
    """
    Complete deterministic factory registry combining ATLAS's baseline
    ``rule_based`` strategy with the extended research library.
    """
    factories = default_strategy_factories()
    factories.update(
        {
            "trend_breakout": lambda params: TrendBreakoutStrategy(**dict(params)),
            "mean_reversion": lambda params: MeanReversionStrategy(**dict(params)),
            "momentum_pullback": lambda params: MomentumPullbackStrategy(**dict(params)),
        }
    )
    return factories


def build_default_candidate_suite(
    *,
    backtest: BacktestConfig | None = None,
) -> tuple[ResearchCandidate, ...]:
    """
    Deterministic multi-family candidate suite for head-to-head research
    evaluation inside ``ResearchPipeline``.
    """
    bt = backtest or BacktestConfig()
    return (
        ResearchCandidate(
            candidate_id="rule_based_default",
            name="Rule-Based Baseline",
            strategy_id="rule_based",
            parameters={},
            backtest=bt,
        ),
        ResearchCandidate(
            candidate_id="rule_based_strict",
            name="Rule-Based Strict (0.75)",
            strategy_id="rule_based",
            parameters={"buy_threshold": 0.75, "sell_threshold": -0.75},
            backtest=bt,
        ),
        ResearchCandidate(
            candidate_id="trend_breakout_12",
            name="Trend Breakout (12-bar)",
            strategy_id="trend_breakout",
            parameters={"lookback": 12, "min_volume_ratio": 0.0, "require_sma50_alignment": True},
            backtest=bt,
        ),
        ResearchCandidate(
            candidate_id="trend_breakout_20_vol",
            name="Trend Breakout (20-bar, Vol>=1.1)",
            strategy_id="trend_breakout",
            parameters={"lookback": 20, "min_volume_ratio": 1.1, "require_sma50_alignment": True},
            backtest=bt,
        ),
        ResearchCandidate(
            candidate_id="mean_reversion_bb_rsi",
            name="Mean Reversion (RSI 32/68 + BB)",
            strategy_id="mean_reversion",
            parameters={"rsi_oversold": 32.0, "rsi_overbought": 68.0},
            backtest=bt,
        ),
        ResearchCandidate(
            candidate_id="momentum_pullback_core",
            name="Momentum Pullback Core",
            strategy_id="momentum_pullback",
            parameters={"min_ema_spread_pct": 0.05, "min_momentum_20_pct": 0.05},
            backtest=bt,
        ),
    )


def run_strategy_tournament(
    *,
    symbol: str,
    timeframe: str = "1m",
    raw_frame: pd.DataFrame | None = None,
    source: str = "sqlite",
    candidates: Sequence[ResearchCandidate] | None = None,
    quality_config: DataQualityConfig | None = None,
    walk_forward_config: WalkForwardConfig | None = None,
    evaluation_policy: StrategyEvaluationPolicy | None = None,
    ranking_policy: RankingPolicy | None = None,
    deployment_policy: DeploymentPolicy | None = None,
    selection_provider: SelectionProvider | None = None,
    evaluation_time: datetime | None = None,
) -> ResearchGateOutcome:
    """
    Run a read-only multi-strategy tournament through data validation,
    ``ResearchPipeline`` (using ``research_strategy_factories()``), and
    ``DecisionEngine``.
    """
    now = evaluation_time or datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("evaluation_time must be a timezone-aware datetime")

    if raw_frame is None:
        candles = load_candles(symbol=symbol, timeframe=timeframe)
        frame = candles_to_frame(candles)
    else:
        frame = raw_frame

    cleaned, quality = validate_ohlcv_frame(
        frame,
        symbol=symbol,
        timeframe=timeframe,
        config=quality_config,
    )
    if not quality.passed:
        return ResearchGateOutcome(
            evaluated_at=now,
            data_quality=quality,
            batch_result=None,
            deployment_decision=None,
        )

    featured = drop_warmup_rows(calculate_indicators(cleaned))
    wf_cfg = walk_forward_config or WalkForwardConfig(
        train_bars=60,
        test_bars=20,
        step_bars=20,
        minimum_train_trades=0,
        minimum_test_trades=0,
    )

    min_required = wf_cfg.train_bars + wf_cfg.test_bars
    if len(featured) < min_required:
        failed_quality = DataQualityReport(
            symbol=quality.symbol,
            timeframe=quality.timeframe,
            passed=False,
            row_count=quality.row_count,
            duplicate_timestamps=quality.duplicate_timestamps,
            out_of_order_timestamps=quality.out_of_order_timestamps,
            invalid_ohlc_bars=quality.invalid_ohlc_bars,
            non_positive_price_bars=quality.non_positive_price_bars,
            negative_volume_bars=quality.negative_volume_bars,
            zero_volume_bars=quality.zero_volume_bars,
            gap_count=quality.gap_count,
            gap_ratio=quality.gap_ratio,
            extreme_jump_bars=quality.extreme_jump_bars,
            issues=quality.issues
            + (f"post-warmup rows ({len(featured)}) < walk-forward requirement ({min_required})",),
        )
        return ResearchGateOutcome(
            evaluated_at=now,
            data_quality=failed_quality,
            batch_result=None,
            deployment_decision=None,
        )

    descriptor = DatasetDescriptor.from_frame(
        featured,
        source=source,
        symbol=symbol,
        timeframe=timeframe,
    )
    request = ResearchRequest(
        dataset=descriptor,
        candidates=tuple(candidates) if candidates is not None else build_default_candidate_suite(),
        walk_forward_config=wf_cfg,
        evaluation_policy=evaluation_policy or StrategyEvaluationPolicy(),
        ranking_policy=ranking_policy or RankingPolicy(),
    )

    pipeline = ResearchPipeline(
        strategy_factories=research_strategy_factories(),
        selection_provider=selection_provider,
    )
    batch = pipeline.run(request, featured)
    decision = DecisionEngine(policy=deployment_policy or DeploymentPolicy()).decide(batch, now=now)

    return ResearchGateOutcome(
        evaluated_at=now,
        data_quality=quality,
        batch_result=batch,
        deployment_decision=decision,
    )


def format_tournament_table(outcome: ResearchGateOutcome) -> str:
    """Format a compact, human-readable leaderboard for a tournament outcome."""
    lines = [outcome.format_summary()]
    if outcome.batch_result is None or not outcome.batch_result.ranked_candidates:
        return "\n".join(lines)

    lines.append("")
    lines.append("Strategy Tournament Leaderboard:")
    lines.append(
        f"{'Rank':<5} {'Candidate':<24} {'Score':>7} {'Ret%':>8} {'DD%':>7} "
        f"{'Trades':>6} {'Win%':>6} {'Eval':<5} {'WF':<5} {'Accepted'}"
    )
    lines.append("-" * 92)

    for rank, entry in enumerate(outcome.batch_result.ranked_candidates, start=1):
        m = entry.metrics_used
        lines.append(
            f"{rank:<5} {entry.candidate_id:<24} {entry.score:7.2f} "
            f"{float(m.get('total_return_pct', 0.0)):8.2f} "
            f"{float(m.get('max_drawdown_pct', 0.0)):7.2f} "
            f"{int(m.get('total_trades', 0)):6d} "
            f"{float(m.get('win_rate_pct', 0.0)):6.1f} "
            f"{entry.evaluation_decision:<5} {entry.robustness_decision:<5} "
            f"{entry.accepted}"
        )

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.strategy_library",
        description="Read-only multi-strategy research tournament CLI for ATLAS.",
    )
    parser.add_argument("--symbol", type=str, default="BTCUSDT")
    parser.add_argument("--timeframe", type=str, default="1m")
    parser.add_argument("--train-bars", type=int, default=60)
    parser.add_argument("--test-bars", type=int, default=20)
    parser.add_argument("--step-bars", type=int, default=20)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict-exit", action="store_true")
    args = parser.parse_args(argv)

    outcome = run_strategy_tournament(
        symbol=args.symbol.strip().upper(),
        timeframe=args.timeframe.strip(),
        walk_forward_config=WalkForwardConfig(
            train_bars=args.train_bars,
            test_bars=args.test_bars,
            step_bars=args.step_bars,
            minimum_train_trades=0,
            minimum_test_trades=0,
        ),
    )

    if args.json:
        print(json.dumps(outcome.to_dict(), indent=2, allow_nan=False))
    else:
        print(format_tournament_table(outcome))

    if args.strict_exit and not outcome.approved:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())