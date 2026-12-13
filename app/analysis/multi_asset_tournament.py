"""
Multi-asset strategy tournament aggregation for ATLAS research.

Architecture guarantees:
- Strictly advisory and read-only: NEVER imports ``app.trading``,
  ``app.risk``, or ``app.strategy``, never issues orders, and refuses
  ``.db`` / ``.sqlite`` / ``.sqlite3`` / ``atlas.db`` report output paths.
- Fail-closed & deterministic: rejects empty bundles, duplicate symbols, and
  naive ``evaluation_time`` timestamps before running any tournament; assets
  that fail validation surface as ``DATA_UNAVAILABLE`` rows instead of being
  silently dropped or fabricated.
- Reuses the offline quant lab (``build_quant_lab_report``) per asset so the
  tournament inherits its causal walk-forward windows and Monte Carlo audit.
- Strict JSON serialization (``allow_nan=False`` compatible) and Markdown
  rendering across CRYPTO, GOLD, FX, and STOCKS.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
from typing import Any

from app.analysis.history_loader import (
    FORBIDDEN_DB_SUFFIXES,
    _parse_cli_asset_arg,
    load_multi_asset_bundle_from_files,
)
from app.analysis.multi_asset_history import MultiAssetHistoryBundle
from app.analysis.quant_report import build_quant_lab_report
from app.analysis.walk_forward import WalkForwardConfig

_FORBIDDEN_OUTPUT_NAMES: frozenset[str] = frozenset({"atlas.db"})


def _finite_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    return num if math.isfinite(num) else None


def _ensure_safe_output_path(path: str | Path) -> Path:
    """Fail closed on database output paths (including atlas.db by name)."""
    resolved = Path(str(path).strip())
    if (
        resolved.suffix.lower() in FORBIDDEN_DB_SUFFIXES
        or resolved.name.lower() in _FORBIDDEN_OUTPUT_NAMES
    ):
        raise ValueError(
            f"refusing to write tournament report into database path: {resolved}"
        )
    return resolved


@dataclass(frozen=True, slots=True)
class AssetTournamentSummary:
    """Aggregated quant-lab tournament outcome for a single instrument."""

    symbol: str
    asset_class: str
    timeframe: str
    row_count: int
    quality_passed: bool
    selected_candidate_id: str | None
    approved_candidate_count: int
    total_candidates: int
    best_oos_return_pct: float | None
    best_oos_sharpe: float | None
    best_oos_max_drawdown_pct: float | None
    mc_ruin_probability_pct: float | None
    rejection_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "asset_class": self.asset_class,
            "timeframe": self.timeframe,
            "row_count": self.row_count,
            "quality_passed": self.quality_passed,
            "selected_candidate_id": self.selected_candidate_id,
            "approved_candidate_count": self.approved_candidate_count,
            "total_candidates": self.total_candidates,
            "best_oos_return_pct": (
                round(self.best_oos_return_pct, 4)
                if self.best_oos_return_pct is not None
                else None
            ),
            "best_oos_sharpe": (
                round(self.best_oos_sharpe, 4)
                if self.best_oos_sharpe is not None
                else None
            ),
            "best_oos_max_drawdown_pct": (
                round(self.best_oos_max_drawdown_pct, 4)
                if self.best_oos_max_drawdown_pct is not None
                else None
            ),
            "mc_ruin_probability_pct": (
                round(self.mc_ruin_probability_pct, 4)
                if self.mc_ruin_probability_pct is not None
                else None
            ),
            "rejection_reasons": list(self.rejection_reasons),
        }


@dataclass(frozen=True, slots=True)
class MultiAssetTournamentReport:
    """Deterministic multi-asset strategy tournament report."""

    generated_at: datetime
    total_assets: int
    assets_with_approved_strategy: int
    summaries: tuple[AssetTournamentSummary, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "advisory_only": True,
            "generated_at": self.generated_at.isoformat(),
            "summary": {
                "total_assets": self.total_assets,
                "assets_with_approved_strategy": self.assets_with_approved_strategy,
            },
            "summaries": [s.to_dict() for s in self.summaries],
        }

    def format_markdown(self) -> str:
        lines = [
            "# ATLAS Multi-Asset Strategy Tournament",
            (
                f"Generated at: `{self.generated_at.isoformat()}` | "
                f"Assets: **{self.total_assets}** | "
                f"With approved strategy: **{self.assets_with_approved_strategy}/{self.total_assets}**"
            ),
            "",
            "| Symbol | Asset Class | TF | Rows | Quality | Selected | Approved | Candidates | OOS Ret % | OOS Sharpe | OOS Max DD % | MC Ruin % |",
            "| :--- | :--- | :--- | ---: | :---: | :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        for s in self.summaries:
            oos_ret = (
                f"{s.best_oos_return_pct:+.2f}"
                if s.best_oos_return_pct is not None
                else "n/a"
            )
            oos_sharpe = (
                f"{s.best_oos_sharpe:+.3f}" if s.best_oos_sharpe is not None else "n/a"
            )
            oos_dd = (
                f"{s.best_oos_max_drawdown_pct:.2f}"
                if s.best_oos_max_drawdown_pct is not None
                else "n/a"
            )
            ruin = (
                f"{s.mc_ruin_probability_pct:.1f}"
                if s.mc_ruin_probability_pct is not None
                else "n/a"
            )
            selected = (
                f"`{s.selected_candidate_id}`" if s.selected_candidate_id else "none"
            )
            qual = "PASS" if s.quality_passed else "BLOCKED"
            lines.append(
                f"| `{s.symbol}` | {s.asset_class} | {s.timeframe} | {s.row_count} | {qual} | "
                f"{selected} | {s.approved_candidate_count} | {s.total_candidates} | "
                f"{oos_ret} | {oos_sharpe} | {oos_dd} | {ruin} |"
            )

        blocked = [s for s in self.summaries if s.rejection_reasons]
        if blocked:
            lines.extend(["", "## Rejection Reasons", ""])
            for s in blocked:
                for reason in s.rejection_reasons:
                    lines.append(f"- `{s.symbol}`: {reason}")

        lines.extend(
            [
                "",
                (
                    "> **Advisory Notice:** strictly analytical and read-only. "
                    "No orders are issued and no risk limits are altered."
                ),
            ]
        )
        return "\n".join(lines)


def run_multi_asset_tournament(
    bundles: Sequence[MultiAssetHistoryBundle],
    *,
    walk_forward_config: WalkForwardConfig | None = None,
    mc_simulations: int = 100,
    mc_seed: int = 42,
    evaluation_time: datetime | None = None,
) -> MultiAssetTournamentReport:
    """
    Run the offline quant-lab tournament for every validated bundle and
    aggregate the per-asset outcomes into a single advisory report.
    """
    if isinstance(bundles, (str, bytes)) or not isinstance(bundles, Sequence):
        raise TypeError("bundles must be a sequence of MultiAssetHistoryBundle objects")
    if not bundles:
        raise ValueError("bundles cannot be empty")

    eval_ts = evaluation_time or datetime.now(timezone.utc)
    if not isinstance(eval_ts, datetime) or eval_ts.utcoffset() is None:
        raise ValueError("evaluation_time must be a timezone-aware datetime")

    if (
        isinstance(mc_simulations, bool)
        or not isinstance(mc_simulations, int)
        or mc_simulations < 1
    ):
        raise ValueError("mc_simulations must be an integer >= 1")
    if isinstance(mc_seed, bool) or not isinstance(mc_seed, int):
        raise ValueError("mc_seed must be an integer")

    seen_symbols: set[str] = set()
    for idx, bundle in enumerate(bundles):
        if not isinstance(bundle, MultiAssetHistoryBundle):
            raise TypeError(f"bundles[{idx}] must be a MultiAssetHistoryBundle")
        sym = bundle.spec.symbol.strip().upper()
        if sym in seen_symbols:
            raise ValueError(f"duplicate symbol {sym!r} in bundles")
        seen_symbols.add(sym)

    wf_cfg = walk_forward_config or WalkForwardConfig(
        train_bars=60,
        test_bars=20,
        step_bars=20,
        minimum_train_trades=0,
        minimum_test_trades=0,
    )

    summaries: list[AssetTournamentSummary] = []
    approved_count = 0

    for bundle in bundles:
        symbol = bundle.spec.symbol.strip().upper()
        reasons: list[str] = []
        summary = AssetTournamentSummary(
            symbol=symbol,
            asset_class=bundle.spec.asset_class,
            timeframe=bundle.timeframe,
            row_count=bundle.row_count,
            quality_passed=bool(bundle.quality.passed),
            selected_candidate_id=None,
            approved_candidate_count=0,
            total_candidates=0,
            best_oos_return_pct=None,
            best_oos_sharpe=None,
            best_oos_max_drawdown_pct=None,
            mc_ruin_probability_pct=None,
            rejection_reasons=(),
        )

        if not bundle.quality.passed:
            issues = ", ".join(bundle.quality.issues) or "data quality gate failed"
            reasons.append(f"data quality gate failed: {issues}")
            summaries.append(replace(summary, rejection_reasons=tuple(reasons)))
            continue

        try:
            report = build_quant_lab_report(
                symbol=symbol,
                timeframe=bundle.timeframe,
                raw_frame=bundle.frame,
                walk_forward_config=wf_cfg,
                mc_simulations=mc_simulations,
                mc_seed=mc_seed,
                evaluation_time=eval_ts,
            )
        except ValueError as exc:
            summaries.append(
                replace(summary, rejection_reasons=(f"quant lab failed closed: {exc}",))
            )
            continue

        tournament = report.tournament
        batch = tournament.batch_result
        if batch is None or not tournament.data_quality.passed:
            issues = (
                ", ".join(tournament.data_quality.issues) or "tournament failed closed"
            )
            reasons.append(f"tournament failed closed: {issues}")
            summaries.append(replace(summary, rejection_reasons=tuple(reasons)))
            continue

        approved_ids = {
            score.candidate_id for score in batch.ranked_candidates if score.accepted
        }
        best_by_oos: Any = None
        if approved_ids:
            approved_rows = [
                (batch.result_for(cid), batch.score_for(cid))
                for cid in sorted(approved_ids)
            ]
            approved_rows = [
                (res, score)
                for res, score in approved_rows
                if res is not None and score is not None
            ]
            if approved_rows:
                best_by_oos = max(
                    approved_rows,
                    key=lambda item: item[0].walk_forward_result.aggregate_oos_return_pct,
                )

        best_res = best_by_oos[0] if best_by_oos else None
        best_score = best_by_oos[1] if best_by_oos else None

        if best_res is None:
            top_score = batch.ranked_candidates[0] if batch.ranked_candidates else None
            if top_score is not None:
                reasons.extend(
                    top_score.reasons[:3] or ("no candidate passed the ranking gate",)
                )
            else:
                reasons.append("no candidate completed the tournament")
            ruin_pct = None
        else:
            ruin_pct = None
            for mc in report.monte_carlo:
                if mc.candidate_id == best_res.candidate_id:
                    ruin_pct = mc.prob_loss_pct
                    break

        summary = AssetTournamentSummary(
            symbol=symbol,
            asset_class=bundle.spec.asset_class,
            timeframe=bundle.timeframe,
            row_count=bundle.row_count,
            quality_passed=True,
            selected_candidate_id=batch.selected_candidate_id,
            approved_candidate_count=len(approved_ids),
            total_candidates=batch.total_candidates,
            best_oos_return_pct=(
                _finite_or_none(best_res.walk_forward_result.aggregate_oos_return_pct)
                if best_res is not None
                else None
            ),
            best_oos_sharpe=(
                _finite_or_none(best_score.metrics_used.get("sharpe_ratio"))
                if best_score is not None
                else None
            ),
            best_oos_max_drawdown_pct=(
                _finite_or_none(best_res.backtest_result.max_drawdown_pct)
                if best_res is not None
                else None
            ),
            mc_ruin_probability_pct=ruin_pct,
            rejection_reasons=tuple(reasons),
        )
        if approved_ids:
            approved_count += 1
        summaries.append(summary)

    return MultiAssetTournamentReport(
        generated_at=eval_ts,
        total_assets=len(summaries),
        assets_with_approved_strategy=approved_count,
        summaries=tuple(summaries),
    )


def _build_report_from_cli_specs(
    *,
    asset_specs: Sequence[str],
    resample_to: str | None,
    sort_timestamps: bool,
    mc_simulations: int,
    mc_seed: int,
) -> MultiAssetTournamentReport:
    bundles: list[MultiAssetHistoryBundle] = []
    for raw_spec in asset_specs:
        spec, paths = _parse_cli_asset_arg(raw_spec)
        bundles.append(
            load_multi_asset_bundle_from_files(
                spec=spec,
                file_paths=paths,
                resample_to=resample_to,
                sort_timestamps=sort_timestamps,
            )
        )
    return run_multi_asset_tournament(
        bundles,
        mc_simulations=mc_simulations,
        mc_seed=mc_seed,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Read-only advisory CLI: multi-asset strategy tournament from local files."""
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.multi_asset_tournament",
        description="ATLAS read-only multi-asset strategy tournament CLI.",
    )
    parser.add_argument(
        "--asset",
        action="append",
        required=True,
        help="Instrument spec as SYMBOL:ASSET_CLASS:TIMEFRAME:PATH1[,PATH2...] "
        "(ASSET_CLASS in CRYPTO, FX, GOLD, STOCKS). Repeatable.",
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
        "--mc-simulations",
        type=int,
        default=100,
        help="Monte Carlo bootstrap count per asset (default: 100).",
    )
    parser.add_argument(
        "--mc-seed",
        type=int,
        default=42,
        help="Deterministic RNG seed (default: 42).",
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

    report = _build_report_from_cli_specs(
        asset_specs=args.asset,
        resample_to=args.resample_to,
        sort_timestamps=args.sort_timestamps,
        mc_simulations=args.mc_simulations,
        mc_seed=args.mc_seed,
    )

    rendered = (
        json.dumps(report.to_dict(), indent=2, allow_nan=False)
        if args.format == "json"
        else report.format_markdown()
    )

    if args.output:
        out_path = _ensure_safe_output_path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")

    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
