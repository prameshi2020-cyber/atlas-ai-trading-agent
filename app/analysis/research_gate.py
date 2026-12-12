"""
Read-only pre-research data quality gate and end-to-end research/deployment
gate runner for ATLAS.

Architecture guarantees:
- Strictly read-only: reads historical candles and evaluates candidates without
  touching broker, risk, positions, orders, or live exchange endpoints.
- Fail-closed data hygiene: rejects duplicate timestamps, non-chronological
  series, broken OHLC geometry, non-positive prices, or excessive missing-bar
  gaps BEFORE any backtest or walk-forward window runs.
- Deterministic authority: delegates candidate evaluation to ResearchPipeline
  and final strategy activation verdict to DecisionEngine (APPROVE / HOLD / REJECT).
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import math
import re
from typing import Any

import pandas as pd

from app.agents.candidate_selector import SelectionProvider
from app.analysis.evaluation import StrategyEvaluationPolicy
from app.analysis.indicators import calculate_indicators, drop_warmup_rows
from app.analysis.ranking import RankingPolicy
from app.analysis.research import (
    BacktestConfig,
    DatasetDescriptor,
    ResearchBatchResult,
    ResearchCandidate,
    ResearchPipeline,
    ResearchRequest,
    default_strategy_factories,
)
from app.analysis.walk_forward import WalkForwardConfig
from app.database.models import load_candles
from app.decision.engine import DecisionEngine
from app.decision.models import DeploymentDecision
from app.decision.policy import DeploymentPolicy

_TIMEFRAME_RE = re.compile(r"^(?P<count>[1-9][0-9]*)(?P<unit>[mhdw])$")
_UNIT_SECONDS: dict[str, int] = {
    "m": 60,
    "h": 3_600,
    "d": 86_400,
    "w": 604_800,
}
_REQUIRED_OHLCV_COLUMNS: tuple[str, ...] = (
    "timestamp",
    "open",
    "high",
    "low",
    "close",
    "volume",
)


def _timeframe_seconds(timeframe: str) -> int:
    match = _TIMEFRAME_RE.match(timeframe.strip())
    if not match:
        raise ValueError(
            f"invalid timeframe {timeframe!r}; expected e.g. '1m', '15m', '1h', '4h', '1d'"
        )
    return int(match.group("count")) * _UNIT_SECONDS[match.group("unit")]


def _is_finite(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return math.isfinite(float(value))
    return False


# ---------------------------------------------------------------------------
# Fail-closed market data quality gate
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DataQualityConfig:
    """Thresholds enforced before historical candles enter ResearchPipeline."""

    minimum_rows: int = 80
    max_gap_ratio: float = 0.05
    max_single_bar_jump_pct: float = 50.0
    allow_zero_volume: bool = True

    def __post_init__(self) -> None:
        if isinstance(self.minimum_rows, bool) or self.minimum_rows < 3:
            raise ValueError("minimum_rows must be an integer >= 3")
        if not _is_finite(self.max_gap_ratio) or not 0.0 <= float(self.max_gap_ratio) <= 1.0:
            raise ValueError("max_gap_ratio must be within [0.0, 1.0]")
        if not _is_finite(self.max_single_bar_jump_pct) or float(self.max_single_bar_jump_pct) <= 0.0:
            raise ValueError("max_single_bar_jump_pct must be > 0")


@dataclass(frozen=True, slots=True)
class DataQualityReport:
    """Deterministic audit verdict over an OHLCV candle dataset."""

    symbol: str
    timeframe: str
    passed: bool
    row_count: int
    duplicate_timestamps: int
    out_of_order_timestamps: int
    invalid_ohlc_bars: int
    non_positive_price_bars: int
    negative_volume_bars: int
    zero_volume_bars: int
    gap_count: int
    gap_ratio: float
    extreme_jump_bars: int
    issues: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "passed": self.passed,
            "row_count": self.row_count,
            "duplicate_timestamps": self.duplicate_timestamps,
            "out_of_order_timestamps": self.out_of_order_timestamps,
            "invalid_ohlc_bars": self.invalid_ohlc_bars,
            "non_positive_price_bars": self.non_positive_price_bars,
            "negative_volume_bars": self.negative_volume_bars,
            "zero_volume_bars": self.zero_volume_bars,
            "gap_count": self.gap_count,
            "gap_ratio": round(self.gap_ratio, 6),
            "extreme_jump_bars": self.extreme_jump_bars,
            "issues": list(self.issues),
        }


def validate_ohlcv_frame(
    frame: pd.DataFrame,
    *,
    symbol: str,
    timeframe: str,
    config: DataQualityConfig | None = None,
) -> tuple[pd.DataFrame, DataQualityReport]:
    """
    Validate an OHLCV DataFrame against strict structural and temporal rules.

    Returns ``(normalized_utc_frame, DataQualityReport)``. Never mutates the
    caller's DataFrame.
    """
    cfg = config or DataQualityConfig()
    expected_step = timedelta(seconds=_timeframe_seconds(timeframe))

    if not isinstance(frame, pd.DataFrame):
        raise TypeError("frame must be a pandas DataFrame")

    missing = set(_REQUIRED_OHLCV_COLUMNS) - set(frame.columns)
    if missing:
        raise ValueError(f"OHLCV frame missing required columns: {sorted(missing)}")

    issues: list[str] = []
    row_count = len(frame)

    if row_count < cfg.minimum_rows:
        issues.append(
            f"insufficient rows: {row_count} < minimum_rows={cfg.minimum_rows}"
        )

    if row_count == 0:
        report = DataQualityReport(
            symbol=symbol,
            timeframe=timeframe,
            passed=False,
            row_count=0,
            duplicate_timestamps=0,
            out_of_order_timestamps=0,
            invalid_ohlc_bars=0,
            non_positive_price_bars=0,
            negative_volume_bars=0,
            zero_volume_bars=0,
            gap_count=0,
            gap_ratio=0.0,
            extreme_jump_bars=0,
            issues=tuple(issues),
        )
        return frame.copy(), report

    cleaned = frame.loc[:, list(_REQUIRED_OHLCV_COLUMNS)].copy().reset_index(drop=True)
    timestamps = pd.to_datetime(cleaned["timestamp"], utc=True, errors="coerce")

    if timestamps.isna().any():
        bad_ts = int(timestamps.isna().sum())
        issues.append(f"{bad_ts} unparseable timestamp(s) found")
        report = DataQualityReport(
            symbol=symbol,
            timeframe=timeframe,
            passed=False,
            row_count=row_count,
            duplicate_timestamps=0,
            out_of_order_timestamps=0,
            invalid_ohlc_bars=0,
            non_positive_price_bars=0,
            negative_volume_bars=0,
            zero_volume_bars=0,
            gap_count=0,
            gap_ratio=0.0,
            extreme_jump_bars=0,
            issues=tuple(issues),
        )
        return cleaned, report

    cleaned["timestamp"] = timestamps

    duplicate_timestamps = int(timestamps.duplicated().sum())
    if duplicate_timestamps > 0:
        issues.append(f"{duplicate_timestamps} duplicate timestamp(s) detected")

    diffs = timestamps.diff().iloc[1:]
    out_of_order_timestamps = int((diffs < timedelta(0)).sum())
    if out_of_order_timestamps > 0:
        issues.append(f"{out_of_order_timestamps} out-of-order timestamp transition(s)")

    gap_count = int((diffs > expected_step).sum())
    gap_ratio = gap_count / max(row_count - 1, 1)
    if gap_ratio > cfg.max_gap_ratio:
        issues.append(
            f"timestamp gap ratio {gap_ratio:.2%} exceeds limit {cfg.max_gap_ratio:.2%} "
            f"({gap_count} gaps across {row_count - 1} intervals)"
        )

    opens = pd.to_numeric(cleaned["open"], errors="coerce")
    highs = pd.to_numeric(cleaned["high"], errors="coerce")
    lows = pd.to_numeric(cleaned["low"], errors="coerce")
    closes = pd.to_numeric(cleaned["close"], errors="coerce")
    volumes = pd.to_numeric(cleaned["volume"], errors="coerce")

    non_finite_mask = (
        opens.isna()
        | highs.isna()
        | lows.isna()
        | closes.isna()
        | volumes.isna()
    )
    non_positive_mask = (opens <= 0) | (highs <= 0) | (lows <= 0) | (closes <= 0)
    non_positive_price_bars = int((non_finite_mask | non_positive_mask).sum())
    if non_positive_price_bars > 0:
        issues.append(f"{non_positive_price_bars} bar(s) have non-positive or NaN OHLC prices")

    negative_volume_bars = int((volumes < 0).sum())
    if negative_volume_bars > 0:
        issues.append(f"{negative_volume_bars} bar(s) have negative volume")

    zero_volume_bars = int((volumes == 0).sum())
    if not cfg.allow_zero_volume and zero_volume_bars > 0:
        issues.append(f"{zero_volume_bars} bar(s) have zero volume")

    invalid_ohlc_mask = (
        (highs < opens)
        | (highs < closes)
        | (lows > opens)
        | (lows > closes)
        | (highs < lows)
    )
    invalid_ohlc_bars = int(invalid_ohlc_mask.sum())
    if invalid_ohlc_bars > 0:
        issues.append(f"{invalid_ohlc_bars} bar(s) violate OHLC high/low bounds")

    prev_close = closes.shift(1)
    bar_return_pct = ((closes - prev_close).abs() / prev_close.replace(0, float("nan"))) * 100.0
    extreme_jump_bars = int((bar_return_pct.iloc[1:] > cfg.max_single_bar_jump_pct).sum())
    if extreme_jump_bars > 0:
        issues.append(
            f"{extreme_jump_bars} bar(s) exceed single-bar jump limit "
            f"{cfg.max_single_bar_jump_pct:.1f}%"
        )

    report = DataQualityReport(
        symbol=symbol,
        timeframe=timeframe,
        passed=len(issues) == 0,
        row_count=row_count,
        duplicate_timestamps=duplicate_timestamps,
        out_of_order_timestamps=out_of_order_timestamps,
        invalid_ohlc_bars=invalid_ohlc_bars,
        non_positive_price_bars=non_positive_price_bars,
        negative_volume_bars=negative_volume_bars,
        zero_volume_bars=zero_volume_bars,
        gap_count=gap_count,
        gap_ratio=gap_ratio,
        extreme_jump_bars=extreme_jump_bars,
        issues=tuple(issues),
    )
    return cleaned, report


def candles_to_frame(candles: Sequence[Any]) -> pd.DataFrame:
    """Convert database Candle records into a chronological OHLCV DataFrame."""
    rows = [
        {
            "timestamp": c.timestamp,
            "open": float(c.open),
            "high": float(c.high),
            "low": float(c.low),
            "close": float(c.close),
            "volume": float(c.volume),
        }
        for c in candles
    ]
    if not rows:
        return pd.DataFrame(columns=list(_REQUIRED_OHLCV_COLUMNS))
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Unified Research + Deployment Gate Outcome
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ResearchGateOutcome:
    """Complete, auditable output of the pre-research gate + ResearchPipeline + DecisionEngine."""

    evaluated_at: datetime
    data_quality: DataQualityReport
    batch_result: ResearchBatchResult | None
    deployment_decision: DeploymentDecision | None

    @property
    def approved(self) -> bool:
        return (
            self.data_quality.passed
            and self.deployment_decision is not None
            and self.deployment_decision.approved
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "evaluated_at": self.evaluated_at.isoformat(),
            "approved": self.approved,
            "data_quality": self.data_quality.to_dict(),
            "research_batch": (
                self.batch_result.to_dict() if self.batch_result is not None else None
            ),
            "deployment_decision": (
                self.deployment_decision.to_dict()
                if self.deployment_decision is not None
                else None
            ),
        }

    def format_summary(self) -> str:
        lines = [
            f"Research Gate Status: {'APPROVED' if self.approved else 'BLOCKED'}",
            f"Evaluated at: {self.evaluated_at.isoformat()}",
            f"Dataset: {self.data_quality.symbol} ({self.data_quality.timeframe}) | "
            f"rows={self.data_quality.row_count} | quality_passed={self.data_quality.passed}",
        ]
        if self.data_quality.issues:
            lines.append("Data Quality Issues:")
            for issue in self.data_quality.issues:
                lines.append(f"  - {issue}")

        if self.batch_result is not None:
            lines.append(
                f"Research Batch: total={self.batch_result.total_candidates} "
                f"succeeded={self.batch_result.successful_candidates} "
                f"failed={self.batch_result.failed_candidates} "
                f"selected={self.batch_result.selected_candidate_id!r}"
            )

        if self.deployment_decision is not None:
            dec = self.deployment_decision
            lines.append(
                f"Deployment Verdict: {dec.verdict} | candidate={dec.candidate_id!r} | "
                f"strategy={dec.strategy_id!r}"
            )
            if dec.reasons:
                lines.append("Gate Reasons:")
                for reason in dec.reasons:
                    lines.append(f"  - {reason}")

        return "\n".join(lines)


def default_research_candidates() -> tuple[ResearchCandidate, ...]:
    """Deterministic baseline candidate using ATLAS's shipped rule-based strategy."""
    return (
        ResearchCandidate(
            candidate_id="rule_based_default",
            name="Rule-Based Baseline",
            strategy_id="rule_based",
            parameters={},
            backtest=BacktestConfig(),
        ),
    )


def run_research_gate(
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
    Execute the complete read-only research & deployment gate:
    1. Load OHLCV data (from ``raw_frame`` or read-only SQLite ``load_candles``).
    2. Enforce fail-closed ``validate_ohlcv_frame``.
    3. Compute technical indicators and strip warm-up rows.
    4. Run ``ResearchPipeline`` across candidates.
    5. Evaluate the batch through ``DecisionEngine`` to issue ``DeploymentDecision``.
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
            + (
                f"post-warmup rows ({len(featured)}) < walk-forward requirement ({min_required})",
            ),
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
        candidates=tuple(candidates) if candidates is not None else default_research_candidates(),
        walk_forward_config=wf_cfg,
        evaluation_policy=evaluation_policy or StrategyEvaluationPolicy(),
        ranking_policy=ranking_policy or RankingPolicy(),
    )

    pipeline = ResearchPipeline(
        strategy_factories=default_strategy_factories(),
        selection_provider=selection_provider,
    )
    batch = pipeline.run(request, featured)

    decision_engine = DecisionEngine(policy=deployment_policy or DeploymentPolicy())
    decision = decision_engine.decide(batch, now=now)

    return ResearchGateOutcome(
        evaluated_at=now,
        data_quality=quality,
        batch_result=batch,
        deployment_decision=decision,
    )


# ---------------------------------------------------------------------------
# Read-only CLI entrypoint
# ---------------------------------------------------------------------------


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.research_gate",
        description=(
            "Read-only research & deployment gate CLI for ATLAS. "
            "Validates historical candles, runs walk-forward evaluation, and "
            "prints the deterministic DeploymentDecision."
        ),
    )
    parser.add_argument("--symbol", type=str, default="BTCUSDT", help="Symbol to evaluate (default: BTCUSDT).")
    parser.add_argument("--timeframe", type=str, default="1m", help="Candle timeframe (default: 1m).")
    parser.add_argument("--train-bars", type=int, default=60, help="Walk-forward train window bars (default: 60).")
    parser.add_argument("--test-bars", type=int, default=20, help="Walk-forward test window bars (default: 20).")
    parser.add_argument("--step-bars", type=int, default=20, help="Walk-forward step bars (default: 20).")
    parser.add_argument(
        "--max-gap-ratio",
        type=float,
        default=0.05,
        help="Maximum allowed missing-timestamp ratio in [0, 1] (default: 0.05).",
    )
    parser.add_argument("--json", action="store_true", help="Emit strict JSON output.")
    parser.add_argument(
        "--strict-exit",
        action="store_true",
        help="Return exit code 2 unless DeploymentDecision verdict is APPROVE.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_cli_parser()
    args = parser.parse_args(argv)

    outcome = run_research_gate(
        symbol=args.symbol.strip().upper(),
        timeframe=args.timeframe.strip(),
        quality_config=DataQualityConfig(max_gap_ratio=args.max_gap_ratio),
        walk_forward_config=WalkForwardConfig(
            train_bars=args.train_bars,
            test_bars=args.test_bars,
            step_bars=args.step_bars,
        ),
    )

    if args.json:
        print(json.dumps(outcome.to_dict(), indent=2, allow_nan=False))
    else:
        print(outcome.format_summary())

    if args.strict_exit and not outcome.approved:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())