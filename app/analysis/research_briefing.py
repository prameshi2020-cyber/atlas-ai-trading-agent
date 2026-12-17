"""
Unified multi-asset technical, correlation, and macro-news advisory briefing for ATLAS.

Architecture guarantees:
- Strictly advisory and read-only: NEVER imports ``app.trading``, ``app.risk``,
  or ``app.strategy``, NEVER accesses ``data/atlas.db``, and NEVER executes
  orders or modifies strategy/risk parameters.
- Causal & fail-closed: excludes any news headline published after
  ``generated_at`` (preventing future lookahead leakage), optionally filters
  stale news beyond ``max_news_age``, and validates all inputs before computing
  cross-signal summaries.
- Strict JSON serialization (``allow_nan=False`` compatible) and Markdown
  rendering across CRYPTO, GOLD, FX, and STOCKS, with optional per-timeframe
  offline Meta-Labeling advisory digests.
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Mapping, Sequence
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
from app.analysis.meta_labeling import build_meta_labeling_report_from_candles
from app.analysis.multi_asset_history import VALID_ASSET_CLASSES, MultiAssetHistoryBundle
from app.analysis.multi_asset_report import (
    MultiAssetAssetRow,
    MultiAssetComparisonReport,
    build_multi_asset_report,
)
from app.analysis.portfolio_correlation import (
    PortfolioCorrelationReport,
    analyze_portfolio_correlation,
)
from app.news.analyzer import (
    MarketNewsBriefing,
    NewsItem,
    NewsSignalAssessment,
    build_news_briefing,
    parse_rss_xml,
)

_RISK_RANK: dict[str, int] = {
    "NO_NEWS": 0,
    "LOW": 1,
    "ELEVATED": 2,
    "HIGH": 3,
}


def _mean_finite(values: Sequence[float | None]) -> float | None:
    clean = [float(v) for v in values if v is not None and math.isfinite(float(v))]
    if not clean:
        return None
    return sum(clean) / len(clean)


def _derive_advisory_stance(
    *,
    has_valid_technicals: bool,
    dominant_regime: str,
    news_sentiment: str,
    news_risk_level: str,
) -> str:
    if not has_valid_technicals:
        return "DATA_UNAVAILABLE"
    if news_risk_level == "HIGH" or dominant_regime == "HIGH_VOLATILITY":
        return "DEFENSIVE_HIGH_RISK"
    if dominant_regime == "TRENDING_UP" and news_sentiment == "BULLISH":
        return "ALIGNED_BULLISH"
    if dominant_regime == "TRENDING_DOWN" and news_sentiment == "BEARISH":
        return "ALIGNED_BEARISH"
    if (dominant_regime == "TRENDING_UP" and news_sentiment == "BEARISH") or (
        dominant_regime == "TRENDING_DOWN" and news_sentiment == "BULLISH"
    ):
        return "DIVERGENT_CAUTION"
    return "NEUTRAL_OBSERVE"


def _validate_advisory_digest(raw: Mapping[str, Any], *, label: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise TypeError(f"{label} must be a mapping")
    authority = raw.get("execution_authority")
    if authority != "none":
        raise ValueError(
            f"{label}: expected execution_authority='none' for read-only advisory digest, got {authority!r}"
        )
    headline = str(raw.get("headline") or "").strip()
    if not headline:
        raise ValueError(f"{label}: advisory digest requires a non-empty 'headline'")
    timeframe = str(raw.get("timeframe") or "unknown").strip() or "unknown"
    status = str(raw.get("status") or "unknown").strip() or "unknown"
    raw_notes = raw.get("notes") or []
    if isinstance(raw_notes, (str, bytes)) or not isinstance(raw_notes, Sequence):
        raise ValueError(f"{label}: 'notes' must be a sequence of strings")

    top_driver_raw = raw.get("top_driver")
    top_driver: dict[str, Any] | None = None
    if isinstance(top_driver_raw, Mapping):
        top_driver = {
            "feature": str(top_driver_raw.get("feature") or ""),
            "mean_weight": float(top_driver_raw.get("mean_weight") or 0.0),
            "mean_abs_weight": float(top_driver_raw.get("mean_abs_weight") or 0.0),
            "positive_steps": int(top_driver_raw.get("positive_steps") or 0),
            "total_steps": int(top_driver_raw.get("total_steps") or 0),
        }

    pnl_delta = float(raw.get("oos_net_pnl_delta") or 0.0)
    fee_saved = float(raw.get("oos_fee_saved") or 0.0)
    if not math.isfinite(pnl_delta) or not math.isfinite(fee_saved):
        raise ValueError(f"{label}: OOS PnL/fee deltas must be finite")

    fee_saved_pct_raw = raw.get("oos_fee_saved_pct")
    fee_saved_pct: float | None = None
    if fee_saved_pct_raw is not None:
        fee_saved_pct = float(fee_saved_pct_raw)
        if not math.isfinite(fee_saved_pct):
            raise ValueError(f"{label}: oos_fee_saved_pct must be finite")

    return {
        "mode": "read_only_advisory",
        "execution_authority": "none",
        "timeframe": timeframe,
        "trade_source": str(raw.get("trade_source") or "backtest"),
        "status": status,
        "headline": headline,
        "strongest_regime": (
            str(raw["strongest_regime"]) if raw.get("strongest_regime") is not None else None
        ),
        "weakest_regime": (
            str(raw["weakest_regime"]) if raw.get("weakest_regime") is not None else None
        ),
        "top_driver": top_driver,
        "oos_net_pnl_delta": pnl_delta,
        "oos_fee_saved": fee_saved,
        "oos_fee_saved_pct": fee_saved_pct,
        "calibration_quality": str(raw.get("calibration_quality") or "insufficient_data"),
        "notes": [str(item) for item in raw_notes],
    }


@dataclass(frozen=True, slots=True)
class AssetClassBriefingRow:
    """Cross-signal synthesis row for one asset class (CRYPTO, GOLD, FX, STOCKS)."""

    asset_class: str
    tracked_symbols: tuple[str, ...]
    quality_passed_symbols: tuple[str, ...]
    dominant_regime: str
    average_atr_pct: float | None
    average_volatility_pct: float | None
    news_item_count: int
    news_sentiment: str
    news_average_score: float | None
    news_risk_level: str
    advisory_stance: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_class": self.asset_class,
            "tracked_symbols": list(self.tracked_symbols),
            "quality_passed_symbols": list(self.quality_passed_symbols),
            "dominant_regime": self.dominant_regime,
            "average_atr_pct": (
                round(self.average_atr_pct, 4) if self.average_atr_pct is not None else None
            ),
            "average_volatility_pct": (
                round(self.average_volatility_pct, 4)
                if self.average_volatility_pct is not None
                else None
            ),
            "news_item_count": self.news_item_count,
            "news_sentiment": self.news_sentiment,
            "news_average_score": (
                round(self.news_average_score, 4)
                if self.news_average_score is not None
                else None
            ),
            "news_risk_level": self.news_risk_level,
            "advisory_stance": self.advisory_stance,
        }


@dataclass(frozen=True, slots=True)
class UnifiedResearchBriefing:
    """Deterministic unified technical, correlation, and macro-news research briefing."""

    generated_at: datetime
    portfolio_risk_posture: str
    asset_class_summaries: tuple[AssetClassBriefingRow, ...]
    market_report: MultiAssetComparisonReport
    correlation_report: PortfolioCorrelationReport | None
    news_briefing: MarketNewsBriefing
    excluded_future_news_count: int
    excluded_stale_news_count: int
    meta_labeling_digests: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "advisory_only": True,
            "generated_at": self.generated_at.isoformat(),
            "portfolio_risk_posture": self.portfolio_risk_posture,
            "news_filtering": {
                "included_news_count": self.news_briefing.total_items,
                "excluded_future_news_count": self.excluded_future_news_count,
                "excluded_stale_news_count": self.excluded_stale_news_count,
            },
            "asset_class_summaries": [row.to_dict() for row in self.asset_class_summaries],
            "market_report": self.market_report.to_dict(),
            "correlation_report": (
                self.correlation_report.to_dict() if self.correlation_report is not None else None
            ),
            "news_briefing": self.news_briefing.to_dict(),
            "meta_labeling_digests": [dict(d) for d in self.meta_labeling_digests],
        }

    def format_markdown(self) -> str:
        lines = [
            "# ATLAS Unified Multi-Asset & Macro Research Briefing",
            f"Generated at: `{self.generated_at.isoformat()}` | "
            f"Portfolio Posture: **{self.portfolio_risk_posture}** | "
            f"Macro News Sentiment: **{self.news_briefing.overall_sentiment}** "
            f"({self.news_briefing.average_score:+.2f}) | "
            f"Macro Risk: **{self.news_briefing.overall_risk_level}**",
            f"News Items Evaluated: **{self.news_briefing.total_items}** "
            f"(filtered future: {self.excluded_future_news_count}, "
            f"filtered stale: {self.excluded_stale_news_count})",
            "",
            "## 1. Cross-Asset Technical & Macro Alignment",
            "| Asset Class | Symbols | Valid | Dominant Regime | Avg ATR % | Avg Vol % | News | News Sentiment | News Risk | Advisory Stance |",
            "| :--- | :--- | :---: | :--- | ---: | ---: | ---: | :--- | :---: | :--- |",
        ]
        for row in self.asset_class_summaries:
            syms = ", ".join(f"`{s}`" for s in row.tracked_symbols) if row.tracked_symbols else "none"
            valid_ratio = f"{len(row.quality_passed_symbols)}/{len(row.tracked_symbols)}"
            atr_str = f"{row.average_atr_pct:.2f}" if row.average_atr_pct is not None else "n/a"
            vol_str = (
                f"{row.average_volatility_pct:.2f}" if row.average_volatility_pct is not None else "n/a"
            )
            sent_str = (
                f"{row.news_sentiment} ({row.news_average_score:+.2f})"
                if row.news_average_score is not None
                else row.news_sentiment
            )
            lines.append(
                f"| {row.asset_class} | {syms} | {valid_ratio} | {row.dominant_regime} | "
                f"{atr_str} | {vol_str} | {row.news_item_count} | {sent_str} | "
                f"{row.news_risk_level} | **{row.advisory_stance}** |"
            )

        lines.extend(["", "## 2. Individual Instrument Regime & Volatility", ""])
        lines.append(self.market_report.format_markdown_table())

        if self.correlation_report is not None:
            lines.extend(["", "## 3. Portfolio Correlation & Drawdown Overlap", ""])
            lines.append(self.correlation_report.format_markdown_report())

        lines.extend(["", "## 4. Macro News & Event Highlights", ""])
        lines.append(self.news_briefing.format_summary())

        if self.meta_labeling_digests:
            lines.extend(
                [
                    "",
                    "## 5. Offline Meta-Labeling Advisory Digest (Read-Only)",
                    "",
                    "| Timeframe | Status | Strongest Regime | Weakest Regime | Top Driver | OOS PnL Delta | OOS Fee Saved | Calibration |",
                    "| :--- | :--- | :--- | :--- | :--- | ---: | ---: | :--- |",
                ]
            )
            for digest in self.meta_labeling_digests:
                top_drv = digest.get("top_driver")
                drv_str = (
                    f"`{top_drv['feature']}` ({float(top_drv['mean_weight']):+.3f})"
                    if isinstance(top_drv, Mapping) and top_drv.get("feature")
                    else "n/a"
                )
                strongest = digest.get("strongest_regime") or "n/a"
                weakest = digest.get("weakest_regime") or "n/a"
                lines.append(
                    f"| `{digest['timeframe']}` | `{digest['status']}` | {strongest} | "
                    f"{weakest} | {drv_str} | {float(digest['oos_net_pnl_delta']):+.2f} | "
                    f"{float(digest['oos_fee_saved']):.2f} | `{digest['calibration_quality']}` |"
                )
            lines.append("")
            for digest in self.meta_labeling_digests:
                lines.append(f"- **[{digest['timeframe']}]** {digest['headline']}")
                for note in digest.get("notes") or ():
                    lines.append(f"  - {note}")

        lines.extend(
            [
                "",
                "> **Advisory Notice:** This briefing is strictly analytical and read-only. "
                "It does not issue orders or alter risk limits.",
            ]
        )
        return "\n".join(lines)


def _summarize_asset_classes(
    *,
    market_rows: Sequence[MultiAssetAssetRow],
    assessments: Sequence[NewsSignalAssessment],
) -> tuple[AssetClassBriefingRow, ...]:
    ordered_classes: list[str] = list(VALID_ASSET_CLASSES)
    for r in market_rows:
        if r.asset_class not in ordered_classes:
            ordered_classes.append(r.asset_class)
    for a in assessments:
        for ac in a.asset_classes:
            if ac not in ordered_classes:
                ordered_classes.append(ac)

    rows: list[AssetClassBriefingRow] = []
    for ac in ordered_classes:
        class_market = [r for r in market_rows if r.asset_class == ac]
        class_news = [a for a in assessments if ac in a.asset_classes]
        if not class_market and not class_news:
            continue

        tracked = tuple(sorted(r.symbol for r in class_market))
        valid_rows = [r for r in class_market if r.quality_passed and r.regime != "UNAVAILABLE"]
        valid_syms = tuple(sorted(r.symbol for r in valid_rows))

        if valid_rows:
            regime_counts = Counter(r.regime for r in valid_rows)
            # Deterministic tie-break: highest count first, then alphabetical
            dominant_regime = sorted(
                regime_counts.items(),
                key=lambda item: (-item[1], item[0]),
            )[0][0]
        else:
            dominant_regime = "UNAVAILABLE"

        avg_atr = _mean_finite([r.atr_pct for r in valid_rows])
        avg_vol = _mean_finite([r.volatility_pct for r in valid_rows])

        news_count = len(class_news)
        if news_count == 0:
            news_sentiment = "NO_NEWS"
            news_avg_score: float | None = None
            news_risk = "NO_NEWS"
        else:
            news_avg_score = sum(a.score for a in class_news) / news_count
            if news_avg_score >= 0.15:
                news_sentiment = "BULLISH"
            elif news_avg_score <= -0.15:
                news_sentiment = "BEARISH"
            else:
                news_sentiment = "NEUTRAL"
            news_risk = max(
                (a.risk_level for a in class_news),
                key=lambda lvl: _RISK_RANK.get(lvl, 0),
            )

        stance = _derive_advisory_stance(
            has_valid_technicals=bool(valid_rows),
            dominant_regime=dominant_regime,
            news_sentiment=news_sentiment,
            news_risk_level=news_risk,
        )

        rows.append(
            AssetClassBriefingRow(
                asset_class=ac,
                tracked_symbols=tracked,
                quality_passed_symbols=valid_syms,
                dominant_regime=dominant_regime,
                average_atr_pct=avg_atr,
                average_volatility_pct=avg_vol,
                news_item_count=news_count,
                news_sentiment=news_sentiment,
                news_average_score=news_avg_score,
                news_risk_level=news_risk,
                advisory_stance=stance,
            )
        )

    return tuple(rows)


def _derive_portfolio_posture(
    *,
    market_report: MultiAssetComparisonReport,
    correlation_report: PortfolioCorrelationReport | None,
    news_briefing: MarketNewsBriefing,
) -> str:
    has_high_vol_asset = any(
        r.quality_passed and r.regime == "HIGH_VOLATILITY" for r in market_report.rows
    )
    has_severe_concentration = False
    has_moderate_concentration = False

    if correlation_report is not None:
        for pair in correlation_report.pairs:
            if pair.diversification_regime == "HIGH_CONCENTRATION":
                has_moderate_concentration = True
                if pair.drawdown_overlap_pct >= 50.0:
                    has_severe_concentration = True

    if (
        news_briefing.overall_risk_level == "HIGH"
        or has_high_vol_asset
        or has_severe_concentration
    ):
        return "HIGH_ALERT"

    if (
        news_briefing.overall_risk_level == "ELEVATED"
        or has_moderate_concentration
        or market_report.quality_passed_count < market_report.total_assets
    ):
        return "ELEVATED_CAUTION"

    return "NORMAL_MONITORING"


def _compute_per_timeframe_meta_labeling_digests(
    *,
    bundles: Sequence[MultiAssetHistoryBundle],
    as_of: datetime,
    round_trip_cost_pct: float,
    min_train_trades: int,
    probability_threshold: float,
) -> list[dict[str, Any]]:
    by_timeframe: dict[str, dict[str, pd.DataFrame]] = {}
    for bundle in bundles:
        if not bundle.quality.passed or bundle.frame.empty:
            continue
        ts_series = pd.to_datetime(bundle.frame["timestamp"], utc=True)
        causal_frame = bundle.frame.loc[ts_series <= as_of].copy()
        if causal_frame.empty:
            continue
        tf = str(bundle.timeframe).strip()
        sym = bundle.spec.symbol.strip().upper()
        by_timeframe.setdefault(tf, {})[sym] = causal_frame

    digests: list[dict[str, Any]] = []
    for tf in sorted(by_timeframe):
        report = build_meta_labeling_report_from_candles(
            by_timeframe[tf],
            timeframe=tf,
            round_trip_cost_pct=round_trip_cost_pct,
            min_train_trades=min_train_trades,
            probability_threshold=probability_threshold,
        )
        digests.append(
            _validate_advisory_digest(
                report["advisory_digest"],
                label=f"computed_meta_labeling[{tf}]",
            )
        )
    return digests


def build_unified_research_briefing(
    *,
    bundles: Sequence[MultiAssetHistoryBundle],
    news_items: Sequence[NewsItem] = (),
    generated_at: datetime | None = None,
    max_news_age: timedelta | None = None,
    include_correlation: bool = True,
    min_aligned_bars: int = 30,
    drawdown_threshold_pct: float = 2.0,
    high_vol_quantile: float = 0.75,
    include_meta_labeling: bool = False,
    meta_labeling_digests: Sequence[Mapping[str, Any]] = (),
    meta_labeling_cost_pct: float = 0.30,
    meta_labeling_min_train: int = 20,
    meta_labeling_threshold: float = 0.55,
) -> UnifiedResearchBriefing:
    """
    Build a deterministic, point-in-time advisory research briefing combining
    multi-asset regime/volatility metrics, pairwise return correlation &
    drawdown overlap, macro news sentiment/risk scores, and optional offline
    per-timeframe Meta-Labeling advisory digests.
    """
    if isinstance(bundles, (str, bytes)) or not isinstance(bundles, Sequence):
        raise TypeError("bundles must be a sequence of MultiAssetHistoryBundle objects")
    if not bundles:
        raise ValueError("bundles cannot be empty")

    if isinstance(news_items, (str, bytes)) or not isinstance(news_items, Sequence):
        raise TypeError("news_items must be a sequence of NewsItem objects")

    if isinstance(meta_labeling_digests, (str, bytes)) or not isinstance(
        meta_labeling_digests, Sequence
    ):
        raise TypeError("meta_labeling_digests must be a sequence of mappings")

    now = generated_at or datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("generated_at must be a timezone-aware datetime")

    if max_news_age is not None:
        if not isinstance(max_news_age, timedelta) or max_news_age < timedelta(0):
            raise ValueError("max_news_age must be a non-negative timedelta")

    seen_symbols: set[str] = set()
    for idx, bundle in enumerate(bundles):
        if not isinstance(bundle, MultiAssetHistoryBundle):
            raise TypeError(f"bundles[{idx}] must be a MultiAssetHistoryBundle")
        sym = bundle.spec.symbol.strip().upper()
        if sym in seen_symbols:
            raise ValueError(f"duplicate symbol {sym!r} in bundles")
        seen_symbols.add(sym)

    eligible_news: list[NewsItem] = []
    excluded_future = 0
    excluded_stale = 0

    for idx, item in enumerate(news_items):
        if not isinstance(item, NewsItem):
            raise TypeError(f"news_items[{idx}] must be a NewsItem")
        if item.published_at > now:
            excluded_future += 1
            continue
        if max_news_age is not None and (now - item.published_at) > max_news_age:
            excluded_stale += 1
            continue
        eligible_news.append(item)

    market_report = build_multi_asset_report(bundles, generated_at=now)

    correlation_report: PortfolioCorrelationReport | None = None
    if include_correlation and len(bundles) >= 2:
        correlation_report = analyze_portfolio_correlation(
            bundles,
            min_aligned_bars=min_aligned_bars,
            drawdown_threshold_pct=drawdown_threshold_pct,
            high_vol_quantile=high_vol_quantile,
            generated_at=now,
        )

    news_briefing = build_news_briefing(eligible_news, generated_at=now)

    class_summaries = _summarize_asset_classes(
        market_rows=market_report.rows,
        assessments=news_briefing.assessments,
    )
    posture = _derive_portfolio_posture(
        market_report=market_report,
        correlation_report=correlation_report,
        news_briefing=news_briefing,
    )

    combined_digests: list[dict[str, Any]] = []
    if include_meta_labeling:
        combined_digests.extend(
            _compute_per_timeframe_meta_labeling_digests(
                bundles=bundles,
                as_of=now,
                round_trip_cost_pct=meta_labeling_cost_pct,
                min_train_trades=meta_labeling_min_train,
                probability_threshold=meta_labeling_threshold,
            )
        )
    for idx, raw_digest in enumerate(meta_labeling_digests):
        combined_digests.append(
            _validate_advisory_digest(
                raw_digest,
                label=f"meta_labeling_digests[{idx}]",
            )
        )

    return UnifiedResearchBriefing(
        generated_at=now,
        portfolio_risk_posture=posture,
        asset_class_summaries=class_summaries,
        market_report=market_report,
        correlation_report=correlation_report,
        news_briefing=news_briefing,
        excluded_future_news_count=excluded_future,
        excluded_stale_news_count=excluded_stale,
        meta_labeling_digests=tuple(combined_digests),
    )


def _load_meta_labeling_digest_from_file(raw_path: str) -> dict[str, Any]:
    """Load a pre-computed Meta-Labeling JSON report or advisory digest fail-closed."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("meta-labeling file path cannot be empty")
    path = Path(raw_path.strip())
    if path.suffix.lower() in FORBIDDEN_DB_SUFFIXES:
        raise ValueError(f"refusing to read meta-labeling digest from database file: {path}")
    if not path.exists():
        raise FileNotFoundError(f"meta-labeling file not found: {path}")
    if not path.is_file():
        raise ValueError(f"meta-labeling path is not a regular file: {path}")
    if path.suffix.lower() != ".json":
        raise ValueError(
            f"unsupported meta-labeling file extension {path.suffix!r} for {path}; expected .json"
        )

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: invalid JSON syntax ({exc})") from exc

    if not isinstance(payload, Mapping):
        raise ValueError(f"{path}: meta-labeling JSON root must be an object/dict")

    candidate = payload.get("advisory_digest") if "advisory_digest" in payload else payload
    if not isinstance(candidate, Mapping):
        raise ValueError(f"{path}: 'advisory_digest' must be an object/dict")
    return _validate_advisory_digest(candidate, label=str(path))


def _load_news_items_from_file(raw_path: str, *, fallback_time: datetime) -> list[NewsItem]:
    """Load local .xml (RSS) or .json news records into NewsItem list, fail-closed."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("news file path cannot be empty")
    path = Path(raw_path.strip())
    if path.suffix.lower() in FORBIDDEN_DB_SUFFIXES:
        raise ValueError(f"refusing to read news from database file: {path}")
    if not path.exists():
        raise FileNotFoundError(f"news file not found: {path}")
    if not path.is_file():
        raise ValueError(f"news path is not a regular file: {path}")

    suffix = path.suffix.lower()
    if suffix == ".xml":
        return list(
            parse_rss_xml(
                path.read_text(encoding="utf-8"),
                source=path.stem,
                fallback_time=fallback_time,
            )
        )
    if suffix == ".json":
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
                published_at = pd.Timestamp(published_raw).floor("us").to_pydatetime()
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
    raise ValueError(
        f"unsupported news file extension {suffix!r} for {path}; expected .xml or .json"
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Read-only advisory CLI: build a unified research briefing from local files."""
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.research_briefing",
        description="ATLAS read-only unified multi-asset & macro research briefing CLI.",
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
        "--headline",
        action="append",
        default=[],
        help="Advisory news headline to include in the macro briefing (repeatable).",
    )
    parser.add_argument(
        "--news-source",
        default="manual",
        help="Source label attached to --headline items (default: manual).",
    )
    parser.add_argument(
        "--news-file",
        action="append",
        default=[],
        help="Local news file to load (.xml RSS/Atom or .json list of items); "
        "repeatable. Database extensions are refused.",
    )
    parser.add_argument(
        "--max-news-age-hours",
        type=float,
        default=None,
        help="Optional maximum age of news items in hours (positive float); "
        "older headlines are excluded and counted.",
    )
    parser.add_argument(
        "--include-meta-labeling",
        action="store_true",
        help="Compute in-memory per-timeframe offline Meta-Labeling advisory digests from loaded assets.",
    )
    parser.add_argument(
        "--meta-labeling-file",
        action="append",
        default=[],
        help="Pre-computed Meta-Labeling JSON report or advisory_digest file (repeatable; refuses DB paths).",
    )
    parser.add_argument(
        "--meta-labeling-min-train",
        type=int,
        default=20,
        help="Minimum prior trades before walk-forward scoring when --include-meta-labeling is set (default: 20).",
    )
    parser.add_argument(
        "--meta-labeling-threshold",
        type=float,
        default=0.55,
        help="Filter probability threshold when --include-meta-labeling is set (default: 0.55).",
    )
    parser.add_argument(
        "--meta-labeling-cost-pct",
        type=float,
        default=0.30,
        help="Round-trip cost pct when --include-meta-labeling is set (default: 0.30).",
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

    if (
        args.max_news_age_hours is not None
        and (
            isinstance(args.max_news_age_hours, bool)
            or not math.isfinite(args.max_news_age_hours)
            or args.max_news_age_hours <= 0.0
        )
    ):
        raise ValueError("--max-news-age-hours must be a finite positive number of hours")

    now = datetime.now(timezone.utc)
    bundles: list[MultiAssetHistoryBundle] = []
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

    news_items: list[NewsItem] = [
        NewsItem(title=h, source=args.news_source, published_at=now)
        for h in args.headline
    ]
    for raw_news_path in args.news_file:
        news_items.extend(_load_news_items_from_file(raw_news_path, fallback_time=now))

    loaded_digests: list[dict[str, Any]] = [
        _load_meta_labeling_digest_from_file(raw_ml_path)
        for raw_ml_path in args.meta_labeling_file
    ]

    briefing = build_unified_research_briefing(
        bundles=bundles,
        news_items=news_items,
        generated_at=now,
        max_news_age=(
            timedelta(hours=args.max_news_age_hours)
            if args.max_news_age_hours is not None
            else None
        ),
        include_meta_labeling=args.include_meta_labeling,
        meta_labeling_digests=loaded_digests,
        meta_labeling_cost_pct=args.meta_labeling_cost_pct,
        meta_labeling_min_train=args.meta_labeling_min_train,
        meta_labeling_threshold=args.meta_labeling_threshold,
    )

    rendered = (
        json.dumps(briefing.to_dict(), indent=2, allow_nan=False)
        if args.format == "json"
        else briefing.format_markdown()
    )

    if args.output:
        out_path = Path(args.output)
        if out_path.suffix.lower() in FORBIDDEN_DB_SUFFIXES:
            raise ValueError(f"refusing to write briefing into database path: {out_path}")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")

    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
