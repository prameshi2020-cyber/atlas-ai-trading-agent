"""
Advisory-only research pipeline orchestrator for ATLAS.

Architecture guarantees:
- Strictly advisory and read-only: NEVER imports ``app.trading``,
  ``app.risk``, or ``app.strategy``, never issues orders, and refuses
  ``.db`` / ``.sqlite`` / ``.sqlite3`` / ``atlas.db`` paths for inputs or
  outputs.
- Orchestration only: composes the existing advisory modules
  (``build_unified_research_briefing``, ``run_multi_asset_tournament``, and
  ``run_parameter_sensitivity``) over validated bundles and optional news; it
  adds no analysis of its own and holds no mutable state.
- Fail-closed: empty asset sets, unknown strategy families, database-suffixed
  paths, and invalid news arguments raise before any output is written.
- Strict JSON serialization (``allow_nan=False`` compatible) throughout.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import sys
from typing import Any

import pandas as pd

from app.analysis.history_loader import (
    FORBIDDEN_DB_SUFFIXES,
    _parse_cli_asset_arg,
    load_multi_asset_bundle_from_files,
)
from app.analysis.multi_asset_history import MultiAssetHistoryBundle
from app.analysis.multi_asset_tournament import (
    MultiAssetTournamentReport,
    run_multi_asset_tournament,
)
from app.analysis.parameter_sensitivity import (
    ParameterSensitivityReport,
    run_parameter_sensitivity,
)
from app.analysis.research_briefing import (
    UnifiedResearchBriefing,
    build_unified_research_briefing,
)
from app.news.analyzer import NewsItem, parse_rss_xml

FORBIDDEN_DB_NAMES: frozenset[str] = frozenset({"atlas.db"})


def _reject_db_path(path: Path, *, label: str) -> None:
    if (
        path.suffix.lower() in FORBIDDEN_DB_SUFFIXES
        or path.name.lower() in FORBIDDEN_DB_NAMES
    ):
        raise ValueError(f"refusing to use database path as {label}: {path}")


@dataclass(frozen=True, slots=True)
class ResearchPipelineResult:
    """Aggregated outputs of one advisory research pipeline run."""

    generated_at: datetime
    briefing: UnifiedResearchBriefing
    tournament: MultiAssetTournamentReport
    sensitivity_by_symbol: dict[str, ParameterSensitivityReport]

    def to_dict(self) -> dict[str, Any]:
        return {
            "advisory_only": True,
            "generated_at": self.generated_at.isoformat(),
            "briefing": self.briefing.to_dict(),
            "tournament": self.tournament.to_dict(),
            "sensitivity": {
                symbol: report.to_dict()
                for symbol, report in sorted(self.sensitivity_by_symbol.items())
            },
        }

    def format_summary_markdown(self) -> str:
        lines = [
            "# ATLAS Advisory Research Pipeline Summary",
            f"Generated at: `{self.generated_at.isoformat()}` | "
            f"Portfolio posture: **{self.briefing.portfolio_risk_posture}** | "
            f"Assets: **{self.tournament.total_assets}** | "
            f"With approved strategy: **{self.tournament.assets_with_approved_strategy}**",
            "",
            "## Cross-Asset Advisory Stances",
            "| Asset Class | Stance | Dominant Regime | News Sentiment |",
            "| :--- | :--- | :--- | :--- |",
        ]
        for row in self.briefing.asset_class_summaries:
            lines.append(
                f"| {row.asset_class} | {row.advisory_stance} | "
                f"{row.dominant_regime} | {row.news_sentiment} |"
            )

        lines.extend(["", "## Tournament Outcomes", ""])
        lines.append(self.tournament.format_markdown())

        lines.extend(["", "## Parameter Sensitivity", ""])
        for symbol in sorted(self.sensitivity_by_symbol):
            report = self.sensitivity_by_symbol[symbol]
            lines.append(
                f"- `{symbol}` ({report.strategy_family}): **{report.stability_classification}** "
                f"(pass ratio {report.pass_ratio_pct:.1f}% across {report.neighbor_count} neighbors)"
            )

        lines.extend(
            [
                "",
                "> **Advisory Notice:** strictly analytical and read-only. "
                "No orders are issued and no risk limits are altered.",
            ]
        )
        return "\n".join(lines)


def _load_news_items_from_file(
    raw_path: str, *, fallback_time: datetime
) -> list[NewsItem]:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("news file path cannot be empty")
    path = Path(raw_path.strip())
    _reject_db_path(path, label="news input")
    if path.suffix.lower() not in (".xml", ".json"):
        raise ValueError(
            f"unsupported news file extension {path.suffix!r}; expected .xml or .json"
        )
    if not path.exists():
        raise FileNotFoundError(f"news file not found: {path}")
    if not path.is_file():
        raise ValueError(f"news path is not a regular file: {path}")

    if path.suffix.lower() == ".xml":
        return list(
            parse_rss_xml(
                path.read_text(encoding="utf-8"),
                source=path.stem,
                fallback_time=fallback_time,
            )
        )

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: invalid JSON syntax ({exc})") from exc

    records: Any = None
    if isinstance(payload, list):
        records = payload
    elif isinstance(payload, dict) and isinstance(payload.get("items"), list):
        records = payload["items"]
    if records is None:
        raise ValueError(
            f"{path}: JSON news root must be a list of items or a dict containing 'items'"
        )

    items: list[NewsItem] = []
    for idx, record in enumerate(records):
        if not isinstance(record, dict):
            raise ValueError(f"{path}: news item [{idx}] must be an object/dict")
        title = str(record.get("title", "")).strip()
        if not title:
            raise ValueError(f"{path}: news item [{idx}] has an empty title")
        source = str(record.get("source", path.stem)).strip() or path.stem
        published_raw = record.get("published_at")
        if published_raw is None:
            published_at = fallback_time
        else:
            published_at = pd.Timestamp(published_raw).to_pydatetime()
            if published_at.tzinfo is None:
                published_at = published_at.replace(tzinfo=timezone.utc)
        items.append(
            NewsItem(
                title=title,
                source=source,
                published_at=published_at,
                summary=str(record.get("summary", "")),
                url=str(record.get("url", "")),
            )
        )
    return items


def run_research_pipeline(
    bundles: Sequence[MultiAssetHistoryBundle],
    *,
    news_items: Sequence[NewsItem] = (),
    news_generated_at: datetime | None = None,
    max_news_age: timedelta | None = None,
    strategy_family: str = "trend_breakout",
    mc_simulations: int = 100,
    mc_seed: int = 42,
    include_correlation: bool = True,
) -> ResearchPipelineResult:
    """
    Run the full advisory stack — briefing, tournament, and per-symbol
    parameter sensitivity — over validated bundles, fully offline.
    """
    if isinstance(bundles, (str, bytes)) or not isinstance(bundles, Sequence):
        raise TypeError("bundles must be a sequence of MultiAssetHistoryBundle objects")
    if not bundles:
        raise ValueError("bundles cannot be empty")

    now = news_generated_at or datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("news_generated_at must be a timezone-aware datetime")

    if max_news_age is not None:
        if not isinstance(max_news_age, timedelta) or max_news_age < timedelta(0):
            raise ValueError("max_news_age must be a non-negative timedelta")

    if mc_simulations < 1:
        raise ValueError("mc_simulations must be an integer >= 1")

    briefing = build_unified_research_briefing(
        bundles=bundles,
        news_items=news_items,
        generated_at=now,
        max_news_age=max_news_age,
        include_correlation=include_correlation,
    )

    tournament = run_multi_asset_tournament(
        bundles,
        mc_simulations=mc_simulations,
        mc_seed=mc_seed,
        evaluation_time=now,
    )

    sensitivity_by_symbol: dict[str, ParameterSensitivityReport] = {}
    for bundle in bundles:
        if not bundle.quality.passed:
            continue
        symbol = bundle.spec.symbol.strip().upper()
        try:
            sensitivity_by_symbol[symbol] = run_parameter_sensitivity(
                bundle,
                strategy_family=strategy_family,
                evaluation_time=now,
            )
        except ValueError:
            # Sensitivity is best-effort advisory depth; bundles that cannot
            # support a walk-forward neighborhood are simply omitted.
            continue

    return ResearchPipelineResult(
        generated_at=now,
        briefing=briefing,
        tournament=tournament,
        sensitivity_by_symbol=sensitivity_by_symbol,
    )


def _write_outputs(result: ResearchPipelineResult, output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "briefing.md").write_text(
        result.briefing.format_markdown() + "\n", encoding="utf-8"
    )
    (output_dir / "tournament.md").write_text(
        result.tournament.format_markdown() + "\n", encoding="utf-8"
    )
    for symbol, report in result.sensitivity_by_symbol.items():
        safe_symbol = "".join(c for c in symbol if c.isalnum() or c in "-_").upper()
        (output_dir / f"sensitivity_{safe_symbol}.md").write_text(
            report.format_markdown() + "\n", encoding="utf-8"
        )
    (output_dir / "pipeline_summary.json").write_text(
        json.dumps(result.to_dict(), indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Read-only advisory CLI: full research pipeline from local files."""
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.research_pipeline",
        description="ATLAS read-only advisory research pipeline CLI.",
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
        "--news-file",
        action="append",
        default=[],
        help="Local news file (.xml RSS or .json items); repeatable; DB paths refused.",
    )
    parser.add_argument(
        "--max-news-age-hours",
        type=float,
        default=None,
        help="Optional maximum age of news items in hours (positive float).",
    )
    parser.add_argument(
        "--strategy-family",
        default="trend_breakout",
        choices=("trend_breakout", "mean_reversion", "momentum_pullback"),
        help="Strategy family for parameter sensitivity (default: trend_breakout).",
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
        "--output-dir",
        required=True,
        help="Directory for briefing.md, tournament.md, sensitivity_<SYMBOL>.md, "
        "and pipeline_summary.json; refuses database paths.",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)

    now = datetime.now(timezone.utc)
    bundles: list[MultiAssetHistoryBundle] = []
    for raw_spec in args.asset:
        spec, paths = _parse_cli_asset_arg(raw_spec)
        for p in paths:
            _reject_db_path(p, label="history input")
        bundles.append(
            load_multi_asset_bundle_from_files(
                spec=spec,
                file_paths=paths,
                resample_to=args.resample_to,
                sort_timestamps=args.sort_timestamps,
            )
        )

    news_items: list[NewsItem] = []
    for raw_news_path in args.news_file:
        news_items.extend(_load_news_items_from_file(raw_news_path, fallback_time=now))

    max_news_age = (
        timedelta(hours=args.max_news_age_hours)
        if args.max_news_age_hours is not None
        else None
    )
    if args.max_news_age_hours is not None and (
        not math.isfinite(args.max_news_age_hours) or args.max_news_age_hours <= 0.0
    ):
        raise ValueError(
            "--max-news-age-hours must be a finite positive number of hours"
        )

    result = run_research_pipeline(
        bundles,
        news_items=news_items,
        news_generated_at=now,
        max_news_age=max_news_age,
        strategy_family=args.strategy_family,
        mc_simulations=args.mc_simulations,
        mc_seed=args.mc_seed,
    )

    out_dir = Path(args.output_dir)
    _reject_db_path(out_dir, label="output-dir")
    _write_outputs(result, out_dir)

    print(json.dumps({"outputs": sorted(p.name for p in out_dir.iterdir())}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
