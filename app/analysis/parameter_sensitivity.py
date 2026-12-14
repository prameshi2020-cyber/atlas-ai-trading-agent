"""
Advisory-only parameter neighborhood sensitivity analyzer for ATLAS.

Architecture guarantees:
- Strictly advisory and read-only: NEVER imports ``app.trading``,
  ``app.risk``, or ``app.strategy``, never issues orders, and refuses
  ``.db`` / ``.sqlite`` / ``.sqlite3`` / ``atlas.db`` paths for inputs and
  outputs.
- Offline & deterministic: operates on an in-memory validated
  ``MultiAssetHistoryBundle`` and perturbs a chosen strategy family's
  constructor parameters by fixed ratios; every evaluation runs causal
  walk-forward splits (in-sample / out-of-sample never share rows).
- Fail-closed: insufficient bars, unknown strategy families, non-finite
  metrics, and bad CLI arguments raise instead of producing partial output.
- Strict JSON serialization (``allow_nan=False`` compatible).
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import statistics
import sys
from typing import Any

import pandas as pd

from app.analysis.backtest import BacktestEngine
from app.analysis.evaluation import StrategyEvaluator
from app.analysis.history_loader import (
    FORBIDDEN_DB_SUFFIXES,
    load_multi_asset_bundle_from_files,
)
from app.analysis.indicators import calculate_indicators, drop_warmup_rows
from app.analysis.multi_asset_history import (
    VALID_ASSET_CLASSES,
    AssetClass,
    AssetInstrumentSpec,
    MultiAssetHistoryBundle,
)
from app.analysis.strategy_library import (
    MeanReversionStrategy,
    MomentumPullbackStrategy,
    TrendBreakoutStrategy,
)
from app.analysis.walk_forward import WalkForwardConfig, WalkForwardEngine

FORBIDDEN_DB_NAMES: frozenset[str] = frozenset({"atlas.db"})

_NEIGHBOR_RATIOS: tuple[float, ...] = (0.75, 1.0, 1.25)
_STABILITY_THRESHOLDS: tuple[float, float] = (0.75, 0.50)  # ROBUST / MODERATE / FRAGILE

_INT_FIELDS: dict[str, frozenset[str]] = {
    "trend_breakout": frozenset({"lookback"}),
}

# Every perturbable constructor field per strategy family.
_FAMILY_FIELDS: dict[str, frozenset[str]] = {
    "trend_breakout": frozenset({"lookback", "min_volume_ratio"}),
    "mean_reversion": frozenset({"rsi_oversold", "rsi_overbought"}),
    "momentum_pullback": frozenset({"min_ema_spread_pct", "min_momentum_20_pct"}),
}

_STRATEGY_CLASSES: dict[str, Any] = {
    "trend_breakout": TrendBreakoutStrategy,
    "mean_reversion": MeanReversionStrategy,
    "momentum_pullback": MomentumPullbackStrategy,
}

_BASE_PARAMS: dict[str, dict[str, Any]] = {
    "trend_breakout": {"lookback": 12, "min_volume_ratio": 0.0},
    "mean_reversion": {"rsi_oversold": 32.0, "rsi_overbought": 68.0},
    "momentum_pullback": {"min_ema_spread_pct": 0.05, "min_momentum_20_pct": 0.0},
}


def _reject_db_path(path: Path, *, label: str) -> None:
    if (
        path.suffix.lower() in FORBIDDEN_DB_SUFFIXES
        or path.name.lower() in FORBIDDEN_DB_NAMES
    ):
        raise ValueError(f"refusing to use database path as {label}: {path}")


def _finite_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    return num if math.isfinite(num) else None


@dataclass(frozen=True, slots=True)
class ParameterPointResult:
    """Walk-forward outcome for one perturbed parameter point."""

    parameters: dict[str, Any]
    total_windows: int
    passed_windows: int
    oos_pass_rate_pct: float
    oos_return_pct: float
    oos_sharpe: float | None
    oos_max_drawdown_pct: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "parameters": dict(self.parameters),
            "total_windows": self.total_windows,
            "passed_windows": self.passed_windows,
            "oos_pass_rate_pct": round(self.oos_pass_rate_pct, 4),
            "oos_return_pct": round(self.oos_return_pct, 4),
            "oos_sharpe": round(self.oos_sharpe, 4)
            if self.oos_sharpe is not None
            else None,
            "oos_max_drawdown_pct": round(self.oos_max_drawdown_pct, 4),
        }


@dataclass(frozen=True, slots=True)
class ParameterSensitivityReport:
    """Deterministic parameter neighborhood stability report."""

    generated_at: datetime
    symbol: str
    asset_class: str
    timeframe: str
    strategy_family: str
    neighbor_count: int
    pass_ratio_pct: float
    sharpe_dispersion: float | None
    return_dispersion_pct: float | None
    stability_classification: str
    points: tuple[ParameterPointResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "advisory_only": True,
            "generated_at": self.generated_at.isoformat(),
            "instrument": {
                "symbol": self.symbol,
                "asset_class": self.asset_class,
                "timeframe": self.timeframe,
            },
            "strategy_family": self.strategy_family,
            "summary": {
                "neighbor_count": self.neighbor_count,
                "pass_ratio_pct": round(self.pass_ratio_pct, 4),
                "sharpe_dispersion": (
                    round(self.sharpe_dispersion, 4)
                    if self.sharpe_dispersion is not None
                    else None
                ),
                "return_dispersion_pct": (
                    round(self.return_dispersion_pct, 4)
                    if self.return_dispersion_pct is not None
                    else None
                ),
                "stability_classification": self.stability_classification,
            },
            "points": [p.to_dict() for p in self.points],
        }

    def format_markdown(self) -> str:
        lines = [
            "# ATLAS Parameter Sensitivity Analysis",
            f"Generated at: `{self.generated_at.isoformat()}` | "
            f"Symbol: `{self.symbol}` ({self.asset_class}, {self.timeframe}) | "
            f"Strategy family: **{self.strategy_family}**",
            "",
            f"Neighbors evaluated: **{self.neighbor_count}** | "
            f"Pass ratio: **{self.pass_ratio_pct:.1f}%** | "
            f"Sharpe dispersion: **{self.sharpe_dispersion if self.sharpe_dispersion is not None else 'n/a'}** | "
            f"Return dispersion: **"
            f"{f'{self.return_dispersion_pct:.3f}%' if self.return_dispersion_pct is not None else 'n/a'}** | "
            f"Stability: **{self.stability_classification}**",
            "",
            "| Parameters | Windows | Passed | OOS Pass % | OOS Ret % | OOS Sharpe | OOS Max DD % |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        for p in self.points:
            params = ", ".join(f"{k}={v}" for k, v in sorted(p.parameters.items()))
            sharpe = f"{p.oos_sharpe:+.3f}" if p.oos_sharpe is not None else "n/a"
            lines.append(
                f"| {params} | {p.total_windows} | {p.passed_windows} | "
                f"{p.oos_pass_rate_pct:.1f} | {p.oos_return_pct:+.3f} | {sharpe} | "
                f"{p.oos_max_drawdown_pct:.2f} |"
            )
        lines.extend(
            [
                "",
                "> **Advisory Notice:** strictly analytical and read-only. "
                "No orders are issued and no risk limits are altered.",
            ]
        )
        return "\n".join(lines)


def _perturb(base: dict[str, Any], ratio: float, family: str) -> dict[str, Any]:
    perturbed: dict[str, Any] = {}
    int_fields = _INT_FIELDS.get(family, frozenset())
    for key, value in base.items():
        if key in int_fields:
            perturbed[key] = max(2, int(round(value * ratio)))
        else:
            perturbed[key] = value * ratio
    return perturbed


def _evaluate_point(
    *,
    symbol: str,
    featured: pd.DataFrame,
    family: str,
    parameters: dict[str, Any],
    wf_config: WalkForwardConfig,
) -> ParameterPointResult:
    strategy_cls = _STRATEGY_CLASSES[family]
    engine = WalkForwardEngine(
        strategy_factory=lambda: strategy_cls(**dict(parameters)),
        backtest_kwargs={"initial_capital": 10_000.0},
    )
    wf_result = engine.run(featured, wf_config)

    sharpe_samples: list[float] = []
    for window in wf_result.windows:
        oos_eval = window.out_of_sample_evaluation
        if oos_eval is None or not oos_eval.metrics:
            continue
        sharpe = _finite_or_none(oos_eval.metrics.get("sharpe_ratio"))
        if sharpe is not None:
            sharpe_samples.append(sharpe)

    max_dd = max(
        (
            window.out_of_sample_result.max_drawdown_pct
            for window in wf_result.windows
            if window.out_of_sample_result is not None
        ),
        default=0.0,
    )

    return ParameterPointResult(
        parameters=dict(parameters),
        total_windows=wf_result.total_windows,
        passed_windows=wf_result.passed_windows,
        oos_pass_rate_pct=wf_result.oos_pass_rate_pct,
        oos_return_pct=wf_result.aggregate_oos_return_pct,
        oos_sharpe=(sum(sharpe_samples) / len(sharpe_samples))
        if sharpe_samples
        else None,
        oos_max_drawdown_pct=max_dd,
    )


def run_parameter_sensitivity(
    bundle: MultiAssetHistoryBundle,
    *,
    strategy_family: str = "trend_breakout",
    neighbor_ratios: Sequence[float] = _NEIGHBOR_RATIOS,
    walk_forward_config: WalkForwardConfig | None = None,
    evaluation_time: datetime | None = None,
) -> ParameterSensitivityReport:
    """
    Evaluate walk-forward stability across deterministic parameter
    perturbations of one strategy family on a validated bundle.
    """
    if not isinstance(bundle, MultiAssetHistoryBundle):
        raise TypeError("bundle must be a MultiAssetHistoryBundle")
    if not bundle.quality.passed:
        issues = ", ".join(bundle.quality.issues) or "data quality gate failed"
        raise ValueError(
            f"bundle for {bundle.spec.symbol} failed data quality check: {issues}"
        )
    if strategy_family not in _STRATEGY_CLASSES:
        raise ValueError(
            f"unsupported strategy_family {strategy_family!r}; expected one of {sorted(_STRATEGY_CLASSES)}"
        )

    eval_ts = evaluation_time or datetime.now(timezone.utc)
    if not isinstance(eval_ts, datetime) or eval_ts.utcoffset() is None:
        raise ValueError("evaluation_time must be a timezone-aware datetime")

    ratios = tuple(float(r) for r in neighbor_ratios)
    if not ratios or any(not math.isfinite(r) or r <= 0.0 for r in ratios):
        raise ValueError("neighbor_ratios must be non-empty finite positive floats")

    wf_cfg = walk_forward_config or WalkForwardConfig(
        train_bars=60,
        test_bars=20,
        step_bars=20,
        minimum_train_trades=0,
        minimum_test_trades=0,
    )

    featured = drop_warmup_rows(calculate_indicators(bundle.frame))
    min_required = wf_cfg.train_bars + wf_cfg.test_bars
    if len(featured) < min_required:
        raise ValueError(
            f"insufficient bars for parameter sensitivity: post-warmup rows ({len(featured)}) "
            f"< walk-forward requirement ({min_required})"
        )

    base = dict(_BASE_PARAMS[strategy_family])
    points: list[ParameterPointResult] = []
    for ratio in ratios:
        params = _perturb(base, ratio, strategy_family)
        points.append(
            _evaluate_point(
                symbol=bundle.spec.symbol,
                featured=featured,
                family=strategy_family,
                parameters=params,
                wf_config=wf_cfg,
            )
        )

    passing = sum(1 for p in points if p.oos_pass_rate_pct >= 50.0)
    pass_ratio = (passing / len(points)) * 100.0

    sharpe_vals = [p.oos_sharpe for p in points if p.oos_sharpe is not None]
    sharpe_disp = statistics.pstdev(sharpe_vals) if len(sharpe_vals) >= 2 else None

    ret_vals = [p.oos_return_pct for p in points]
    ret_disp = statistics.pstdev(ret_vals) if len(ret_vals) >= 2 else None

    if pass_ratio >= _STABILITY_THRESHOLDS[0] * 100.0:
        classification = "ROBUST"
    elif pass_ratio >= _STABILITY_THRESHOLDS[1] * 100.0:
        classification = "MODERATE"
    else:
        classification = "FRAGILE"

    return ParameterSensitivityReport(
        generated_at=eval_ts,
        symbol=bundle.spec.symbol,
        asset_class=bundle.spec.asset_class,
        timeframe=bundle.timeframe,
        strategy_family=strategy_family,
        neighbor_count=len(points),
        pass_ratio_pct=pass_ratio,
        sharpe_dispersion=sharpe_disp,
        return_dispersion_pct=ret_disp,
        stability_classification=classification,
        points=tuple(points),
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Read-only advisory CLI: parameter neighborhood sensitivity from local files."""
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.parameter_sensitivity",
        description="ATLAS read-only parameter sensitivity analysis CLI.",
    )
    parser.add_argument(
        "--symbol", required=True, help="Instrument symbol, e.g. BTCUSDT."
    )
    parser.add_argument(
        "--asset-class",
        required=True,
        choices=VALID_ASSET_CLASSES,
        help="Asset class (CRYPTO, FX, GOLD, STOCKS).",
    )
    parser.add_argument(
        "--timeframe",
        default="1m",
        help="Native timeframe of input files (default: 1m).",
    )
    parser.add_argument(
        "--files",
        required=True,
        help="Comma-separated paths to ordered local .csv or .json OHLCV files.",
    )
    parser.add_argument(
        "--resample-to",
        default=None,
        help="Optional target timeframe (e.g. 5m, 15m, 1h).",
    )
    parser.add_argument(
        "--sort-timestamps",
        action="store_true",
        help="Sort rows by timestamp ascending before stitching.",
    )
    parser.add_argument(
        "--strategy-family",
        default="trend_breakout",
        choices=sorted(_STRATEGY_CLASSES),
        help="Strategy family to perturb (default: trend_breakout).",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Output format (default: markdown).",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional output file path (.md or .json); refuses database paths.",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)

    raw_files = [p.strip() for p in args.files.split(",") if p.strip()]
    if not raw_files:
        raise ValueError("--files must specify at least one .csv or .json path")
    for raw in raw_files:
        _reject_db_path(Path(raw), label="history input")

    spec = AssetInstrumentSpec(
        symbol=args.symbol,
        asset_class=args.asset_class,  # type: ignore[arg-type]
        native_timeframe=args.timeframe,
        provider="local_file",
    )
    bundle = load_multi_asset_bundle_from_files(
        spec=spec,
        file_paths=raw_files,
        resample_to=args.resample_to,
        sort_timestamps=args.sort_timestamps,
    )

    report = run_parameter_sensitivity(bundle, strategy_family=args.strategy_family)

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
