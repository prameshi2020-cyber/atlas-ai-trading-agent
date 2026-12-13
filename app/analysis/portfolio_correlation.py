"""
Cross-asset return correlation & drawdown overlap analyzer for ATLAS.

Architecture guarantees:
- Strictly advisory and read-only: NEVER imports ``app.trading``,
  ``app.risk``, or ``app.strategy``, and NEVER accesses ``data/atlas.db``.
- Fail-closed & causal: aligns instruments strictly on exact matching UTC
  timestamps (inner join) before computing bar-to-bar returns and peak-to-trough
  drawdowns, rejecting insufficient overlap, duplicate symbols, failed data
  quality bundles, or non-finite inputs.
- Strict JSON serialization (``allow_nan=False`` compatible): zero-variance
  series yield ``None`` correlations rather than ``NaN``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import argparse
import json
import math
from pathlib import Path
import sys
from typing import Any

import numpy as np
import pandas as pd

from app.analysis.history_loader import (
    FORBIDDEN_DB_SUFFIXES,
    _parse_cli_asset_arg,
    load_multi_asset_bundle_from_files,
)
from app.analysis.multi_asset_history import MultiAssetHistoryBundle


def _safe_pearson(x: np.ndarray, y: np.ndarray) -> float | None:
    if x.ndim != 1 or y.ndim != 1 or len(x) != len(y) or len(x) < 2:
        return None
    if not (np.all(np.isfinite(x)) and np.all(np.isfinite(y))):
        return None

    xc = x - float(np.mean(x))
    yc = y - float(np.mean(y))
    denom_x = float(np.dot(xc, xc))
    denom_y = float(np.dot(yc, yc))
    if denom_x <= 1e-24 or denom_y <= 1e-24 or not math.isfinite(denom_x * denom_y):
        return None

    corr = float(np.dot(xc, yc)) / math.sqrt(denom_x * denom_y)
    if not math.isfinite(corr):
        return None
    return max(-1.0, min(1.0, corr))


def _safe_spearman(x: np.ndarray, y: np.ndarray) -> float | None:
    if len(x) != len(y) or len(x) < 2:
        return None
    if not (np.all(np.isfinite(x)) and np.all(np.isfinite(y))):
        return None
    rank_x = pd.Series(x).rank(method="average").to_numpy(dtype=float)
    rank_y = pd.Series(y).rank(method="average").to_numpy(dtype=float)
    return _safe_pearson(rank_x, rank_y)


def _compute_drawdown_pct_series(closes: np.ndarray) -> np.ndarray:
    running_peak = np.maximum.accumulate(closes)
    dd_pct = ((running_peak - closes) / running_peak) * 100.0
    dd_pct = np.maximum(0.0, dd_pct)
    if not np.all(np.isfinite(dd_pct)):
        raise ValueError("non-finite drawdown encountered during calculation")
    return dd_pct


def _classify_diversification_regime(pearson_corr: float | None) -> str:
    if pearson_corr is None or not math.isfinite(pearson_corr):
        return "UNDEFINED"
    if pearson_corr >= 0.70:
        return "HIGH_CONCENTRATION"
    if pearson_corr >= 0.30:
        return "MODERATE_POSITIVE"
    if pearson_corr > -0.30:
        return "UNCORRELATED"
    return "HEDGING_NEGATIVE"


def _extract_clean_close_series(bundle: MultiAssetHistoryBundle) -> pd.Series:
    symbol = bundle.spec.symbol
    df = bundle.frame
    if df.empty or "timestamp" not in df.columns or "close" not in df.columns:
        raise ValueError(f"{symbol}: bundle frame missing timestamp or close column")

    ts = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    if ts.isna().any():
        raise ValueError(f"{symbol}: bundle frame contains unparseable timestamps")
    if not ts.is_monotonic_increasing or ts.duplicated().any():
        raise ValueError(f"{symbol}: timestamps must be strictly increasing without duplicates")

    closes = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)
    if not np.all(np.isfinite(closes)) or np.any(closes <= 0.0):
        raise ValueError(f"{symbol}: close prices must be finite and strictly positive")

    return pd.Series(closes, index=pd.DatetimeIndex(ts), name=symbol)


@dataclass(frozen=True, slots=True)
class AssetDrawdownSummary:
    """Single-instrument volatility and drawdown profile across its valid window."""

    symbol: str
    asset_class: str
    timeframe: str
    bar_count: int
    max_drawdown_pct: float
    current_drawdown_pct: float
    bar_return_std_pct: float
    time_in_drawdown_pct: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "asset_class": self.asset_class,
            "timeframe": self.timeframe,
            "bar_count": self.bar_count,
            "max_drawdown_pct": round(self.max_drawdown_pct, 4),
            "current_drawdown_pct": round(self.current_drawdown_pct, 4),
            "bar_return_std_pct": round(self.bar_return_std_pct, 4),
            "time_in_drawdown_pct": round(self.time_in_drawdown_pct, 2),
        }


@dataclass(frozen=True, slots=True)
class AssetPairCorrelation:
    """Pairwise return correlation and co-drawdown metrics on aligned UTC bars."""

    symbol_a: str
    asset_class_a: str
    symbol_b: str
    asset_class_b: str
    aligned_return_bars: int
    pearson_corr: float | None
    spearman_corr: float | None
    stress_corr: float | None
    drawdown_overlap_pct: float
    joint_down_bar_pct: float
    diversification_regime: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol_a": self.symbol_a,
            "asset_class_a": self.asset_class_a,
            "symbol_b": self.symbol_b,
            "asset_class_b": self.asset_class_b,
            "aligned_return_bars": self.aligned_return_bars,
            "pearson_corr": round(self.pearson_corr, 4) if self.pearson_corr is not None else None,
            "spearman_corr": round(self.spearman_corr, 4) if self.spearman_corr is not None else None,
            "stress_corr": round(self.stress_corr, 4) if self.stress_corr is not None else None,
            "drawdown_overlap_pct": round(self.drawdown_overlap_pct, 2),
            "joint_down_bar_pct": round(self.joint_down_bar_pct, 2),
            "diversification_regime": self.diversification_regime,
        }


@dataclass(frozen=True, slots=True)
class PortfolioCorrelationReport:
    """Deterministic cross-asset correlation and drawdown overlap report."""

    generated_at: datetime
    drawdown_threshold_pct: float
    high_vol_quantile: float
    asset_summaries: tuple[AssetDrawdownSummary, ...]
    pairs: tuple[AssetPairCorrelation, ...]
    average_pairwise_corr: float | None
    highest_correlation_pair: tuple[str, str] | None
    lowest_correlation_pair: tuple[str, str] | None
    highest_drawdown_overlap_pair: tuple[str, str] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at.isoformat(),
            "parameters": {
                "drawdown_threshold_pct": self.drawdown_threshold_pct,
                "high_vol_quantile": self.high_vol_quantile,
            },
            "summary": {
                "asset_count": len(self.asset_summaries),
                "pair_count": len(self.pairs),
                "average_pairwise_corr": (
                    round(self.average_pairwise_corr, 4)
                    if self.average_pairwise_corr is not None
                    else None
                ),
                "highest_correlation_pair": (
                    list(self.highest_correlation_pair)
                    if self.highest_correlation_pair is not None
                    else None
                ),
                "lowest_correlation_pair": (
                    list(self.lowest_correlation_pair)
                    if self.lowest_correlation_pair is not None
                    else None
                ),
                "highest_drawdown_overlap_pair": (
                    list(self.highest_drawdown_overlap_pair)
                    if self.highest_drawdown_overlap_pair is not None
                    else None
                ),
            },
            "assets": [asset.to_dict() for asset in self.asset_summaries],
            "pairs": [pair.to_dict() for pair in self.pairs],
        }

    def format_markdown_report(self) -> str:
        avg_corr = f"{self.average_pairwise_corr:+.3f}" if self.average_pairwise_corr is not None else "n/a"
        hi_pair = (
            f"{self.highest_correlation_pair[0]}/{self.highest_correlation_pair[1]}"
            if self.highest_correlation_pair
            else "n/a"
        )
        dd_pair = (
            f"{self.highest_drawdown_overlap_pair[0]}/{self.highest_drawdown_overlap_pair[1]}"
            if self.highest_drawdown_overlap_pair
            else "n/a"
        )

        lines = [
            "# ATLAS Cross-Asset Correlation & Drawdown Overlap Report",
            f"Generated at: `{self.generated_at.isoformat()}` | "
            f"Avg Pairwise Corr: **{avg_corr}** | "
            f"Highest Corr Pair: **{hi_pair}** | "
            f"Max DD Overlap Pair: **{dd_pair}**",
            "",
            "## Individual Asset Drawdown & Volatility",
            "| Symbol | Asset Class | TF | Bars | Max DD % | Current DD % | Bar Vol % | Time in DD % |",
            "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
        ]
        for asset in self.asset_summaries:
            lines.append(
                f"| `{asset.symbol}` | {asset.asset_class} | {asset.timeframe} | {asset.bar_count} | "
                f"{asset.max_drawdown_pct:.2f} | {asset.current_drawdown_pct:.2f} | "
                f"{asset.bar_return_std_pct:.3f} | {asset.time_in_drawdown_pct:.1f} |"
            )

        lines.extend(
            [
                "",
                "## Pairwise Correlation & Co-Drawdown Matrix",
                "| Pair | Classes | Aligned Bars | Pearson | Spearman | Stress Corr | DD Overlap % | Joint Down % | Regime |",
                "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
            ]
        )
        for p in self.pairs:
            p_str = f"{p.pearson_corr:+.3f}" if p.pearson_corr is not None else "n/a"
            s_str = f"{p.spearman_corr:+.3f}" if p.spearman_corr is not None else "n/a"
            st_str = f"{p.stress_corr:+.3f}" if p.stress_corr is not None else "n/a"
            lines.append(
                f"| `{p.symbol_a}` / `{p.symbol_b}` | {p.asset_class_a}/{p.asset_class_b} | "
                f"{p.aligned_return_bars} | {p_str} | {s_str} | {st_str} | "
                f"{p.drawdown_overlap_pct:.1f} | {p.joint_down_bar_pct:.1f} | {p.diversification_regime} |"
            )
        return "\n".join(lines)


def analyze_portfolio_correlation(
    bundles: Sequence[MultiAssetHistoryBundle],
    *,
    min_aligned_bars: int = 30,
    drawdown_threshold_pct: float = 2.0,
    high_vol_quantile: float = 0.75,
    require_quality_passed: bool = True,
    generated_at: datetime | None = None,
) -> PortfolioCorrelationReport:
    """
    Compute cross-asset return correlations (Pearson, Spearman, high-volatility
    stress correlation) and drawdown overlap across validated history bundles.
    """
    if isinstance(bundles, (str, bytes)) or not isinstance(bundles, Sequence):
        raise TypeError("bundles must be a sequence of MultiAssetHistoryBundle objects")
    if len(bundles) < 2:
        raise ValueError("at least 2 MultiAssetHistoryBundle objects are required for correlation analysis")

    if isinstance(min_aligned_bars, bool) or not isinstance(min_aligned_bars, int) or min_aligned_bars < 5:
        raise ValueError("min_aligned_bars must be an integer >= 5")
    if (
        isinstance(drawdown_threshold_pct, bool)
        or not isinstance(drawdown_threshold_pct, (int, float))
        or not math.isfinite(drawdown_threshold_pct)
        or drawdown_threshold_pct <= 0.0
    ):
        raise ValueError("drawdown_threshold_pct must be finite and greater than zero")
    if (
        isinstance(high_vol_quantile, bool)
        or not isinstance(high_vol_quantile, (int, float))
        or not math.isfinite(high_vol_quantile)
        or not (0.5 <= float(high_vol_quantile) < 1.0)
    ):
        raise ValueError("high_vol_quantile must be finite and in [0.5, 1.0)")

    now = generated_at or datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("generated_at must be a timezone-aware datetime")

    seen_symbols: set[str] = set()
    prepared: list[tuple[MultiAssetHistoryBundle, pd.Series]] = []

    for idx, bundle in enumerate(bundles):
        if not isinstance(bundle, MultiAssetHistoryBundle):
            raise TypeError(f"bundles[{idx}] must be a MultiAssetHistoryBundle")
        sym = bundle.spec.symbol.strip().upper()
        if sym in seen_symbols:
            raise ValueError(f"duplicate symbol {sym!r} in bundles")
        seen_symbols.add(sym)

        if require_quality_passed and not bundle.quality.passed:
            issues = ", ".join(bundle.quality.issues) or "quality check failed"
            raise ValueError(f"bundle for {sym} failed data quality check: {issues}")

        close_series = _extract_clean_close_series(bundle)
        if len(close_series) < min_aligned_bars + 1:
            raise ValueError(
                f"{sym}: insufficient bars ({len(close_series)}) for min_aligned_bars={min_aligned_bars}"
            )
        prepared.append((bundle, close_series))

    asset_summaries_list: list[AssetDrawdownSummary] = []
    for bundle, close_series in prepared:
        closes = close_series.to_numpy(dtype=float)
        rets_pct = ((closes[1:] - closes[:-1]) / closes[:-1]) * 100.0
        dd_pct = _compute_drawdown_pct_series(closes)
        vol_std_pct = float(np.std(rets_pct, ddof=1)) if len(rets_pct) > 1 else 0.0
        time_in_dd = float(np.mean(dd_pct >= float(drawdown_threshold_pct)) * 100.0)

        asset_summaries_list.append(
            AssetDrawdownSummary(
                symbol=bundle.spec.symbol,
                asset_class=bundle.spec.asset_class,
                timeframe=bundle.timeframe,
                bar_count=len(closes),
                max_drawdown_pct=float(np.max(dd_pct)),
                current_drawdown_pct=float(dd_pct[-1]),
                bar_return_std_pct=vol_std_pct,
                time_in_drawdown_pct=time_in_dd,
            )
        )

    sorted_assets = tuple(sorted(asset_summaries_list, key=lambda a: a.symbol))

    pairs_list: list[AssetPairCorrelation] = []
    for i in range(len(prepared)):
        bundle_a, series_a = prepared[i]
        for j in range(i + 1, len(prepared)):
            bundle_b, series_b = prepared[j]
            aligned = pd.concat([series_a, series_b], axis=1, join="inner").dropna()
            aligned_returns = len(aligned) - 1
            if aligned_returns < min_aligned_bars:
                raise ValueError(
                    f"insufficient overlapping return bars ({aligned_returns} < {min_aligned_bars}) "
                    f"between {bundle_a.spec.symbol} and {bundle_b.spec.symbol}"
                )

            ca = aligned.iloc[:, 0].to_numpy(dtype=float)
            cb = aligned.iloc[:, 1].to_numpy(dtype=float)

            ra = (ca[1:] - ca[:-1]) / ca[:-1]
            rb = (cb[1:] - cb[:-1]) / cb[:-1]

            pearson = _safe_pearson(ra, rb)
            spearman = _safe_spearman(ra, rb)

            abs_ra = np.abs(ra)
            abs_rb = np.abs(rb)
            thresh_a = float(np.quantile(abs_ra, float(high_vol_quantile)))
            thresh_b = float(np.quantile(abs_rb, float(high_vol_quantile)))
            stress_mask = (abs_ra >= thresh_a) | (abs_rb >= thresh_b)
            stress_corr: float | None = None
            if int(np.sum(stress_mask)) >= 5:
                stress_corr = _safe_pearson(ra[stress_mask], rb[stress_mask])

            dd_a = _compute_drawdown_pct_series(ca)
            dd_b = _compute_drawdown_pct_series(cb)
            dd_thresh = float(drawdown_threshold_pct)
            dd_overlap_pct = float(np.mean((dd_a >= dd_thresh) & (dd_b >= dd_thresh)) * 100.0)
            joint_down_pct = float(np.mean((ra < 0.0) & (rb < 0.0)) * 100.0)

            sym_a, class_a = bundle_a.spec.symbol, bundle_a.spec.asset_class
            sym_b, class_b = bundle_b.spec.symbol, bundle_b.spec.asset_class
            if sym_a > sym_b:
                sym_a, sym_b = sym_b, sym_a
                class_a, class_b = class_b, class_a

            pairs_list.append(
                AssetPairCorrelation(
                    symbol_a=sym_a,
                    asset_class_a=class_a,
                    symbol_b=sym_b,
                    asset_class_b=class_b,
                    aligned_return_bars=aligned_returns,
                    pearson_corr=pearson,
                    spearman_corr=spearman,
                    stress_corr=stress_corr,
                    drawdown_overlap_pct=dd_overlap_pct,
                    joint_down_bar_pct=joint_down_pct,
                    diversification_regime=_classify_diversification_regime(pearson),
                )
            )

    sorted_pairs = tuple(
        sorted(
            pairs_list,
            key=lambda p: (
                p.pearson_corr is None,
                -(p.pearson_corr if p.pearson_corr is not None else 0.0),
                p.symbol_a,
                p.symbol_b,
            ),
        )
    )

    finite_pairs = [p for p in sorted_pairs if p.pearson_corr is not None]
    avg_corr = (
        float(sum(p.pearson_corr for p in finite_pairs if p.pearson_corr is not None) / len(finite_pairs))
        if finite_pairs
        else None
    )
    highest_corr_pair = (finite_pairs[0].symbol_a, finite_pairs[0].symbol_b) if finite_pairs else None
    lowest_corr_pair = (finite_pairs[-1].symbol_a, finite_pairs[-1].symbol_b) if finite_pairs else None

    dd_sorted = sorted(
        sorted_pairs,
        key=lambda p: (-p.drawdown_overlap_pct, p.symbol_a, p.symbol_b),
    )
    highest_dd_pair = (dd_sorted[0].symbol_a, dd_sorted[0].symbol_b) if dd_sorted else None

    return PortfolioCorrelationReport(
        generated_at=now,
        drawdown_threshold_pct=float(drawdown_threshold_pct),
        high_vol_quantile=float(high_vol_quantile),
        asset_summaries=sorted_assets,
        pairs=sorted_pairs,
        average_pairwise_corr=avg_corr,
        highest_correlation_pair=highest_corr_pair,
        lowest_correlation_pair=lowest_corr_pair,
        highest_drawdown_overlap_pair=highest_dd_pair,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Read-only advisory CLI: cross-asset correlation & drawdown overlap report."""
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.portfolio_correlation",
        description="ATLAS read-only cross-asset correlation & drawdown overlap CLI.",
    )
    parser.add_argument(
        "--asset",
        action="append",
        required=True,
        help="Instrument spec as SYMBOL:ASSET_CLASS:TIMEFRAME:PATH1[,PATH2...] "
        "(ASSET_CLASS in CRYPTO, FX, GOLD, STOCKS). Repeatable; minimum 2 assets.",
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
        "--min-aligned-bars",
        type=int,
        default=30,
        help="Minimum overlapping return bars required per pair (default: 30).",
    )
    parser.add_argument(
        "--drawdown-threshold-pct",
        type=float,
        default=2.0,
        help="Drawdown threshold in percent for overlap stats (default: 2.0).",
    )
    parser.add_argument(
        "--high-vol-quantile",
        type=float,
        default=0.75,
        help="Quantile for the high-volatility stress correlation (default: 0.75).",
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

    if len(args.asset) < 2:
        raise ValueError("at least 2 --asset specifications are required for correlation analysis")

    bundles = []
    for raw_spec in args.asset:
        spec, paths = _parse_cli_asset_arg(raw_spec)
        bundles.append(
            load_multi_asset_bundle_from_files(
                spec=spec,
                file_paths=paths,
                resample_to=args.resample_to,
                sort_timestamps=args.sort_timestamps,
            )
        )

    report = analyze_portfolio_correlation(
        bundles,
        min_aligned_bars=args.min_aligned_bars,
        drawdown_threshold_pct=args.drawdown_threshold_pct,
        high_vol_quantile=args.high_vol_quantile,
    )

    rendered = (
        json.dumps(report.to_dict(), indent=2, allow_nan=False)
        if args.format == "json"
        else report.format_markdown_report()
    )

    if args.output:
        out_path = Path(args.output)
        if out_path.suffix.lower() in FORBIDDEN_DB_SUFFIXES:
            raise ValueError(f"refusing to write report into database path: {out_path}")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")

    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))