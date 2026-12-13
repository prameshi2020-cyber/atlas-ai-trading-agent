"""
Advisory-only News & Macro Risk Analyzer for ATLAS.

Architecture guarantees:
- Strictly advisory and read-only: NEVER imports ``app.trading``, ``app.risk``,
  or ``app.strategy``, and NEVER issues orders or modifies risk parameters.
- Deterministic & offline-safe: sentiment scoring, asset tagging (crypto,
  gold, FX, equities), and high-impact macro event detection run purely in
  memory with zero external NLP dependencies.
- Standard-library RSS/Atom XML parser with safe fallback when offline.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import re
from typing import Any, Literal
import xml.etree.ElementTree as ET

SentimentLabel = Literal["BULLISH", "BEARISH", "NEUTRAL"]
RiskLevel = Literal["LOW", "ELEVATED", "HIGH"]

_WORD_RE = re.compile(r"[a-z0-9]+")

_BEARISH_PHRASES: tuple[str, ...] = (
    "delaying rate cuts",
    "delay rate cuts",
    "rate hikes",
    "rate hike",
    "hawkish",
    "higher for longer",
    "sticky inflation",
    "persistent inflation",
    "net outflows",
    "bank run",
)

_BULLISH_PHRASES: tuple[str, ...] = (
    "rate cut",
    "rate cuts",
    "dovish",
    "net inflows",
    "etf approval",
    "etf approved",
)

_BULLISH_TERMS: frozenset[str] = frozenset(
    {
        "rally", "surge", "breakout", "adoption", "approval", "approved",
        "inflow", "inflows", "upgrade", "bullish", "record", "growth",
        "easing", "stimulus", "expansion", "recovery",
        "partnership", "institutional", "accumulation", "soar", "gain",
        "gains", "rebound", "beat", "beats", "strong", "optimism",
    }
)

_BEARISH_TERMS: frozenset[str] = frozenset(
    {
        "crash", "plunge", "dump", "hack", "hacked", "exploit", "ban",
        "banned", "lawsuit", "sec", "indictment", "bankruptcy", "insolvent",
        "outflow", "outflows", "bearish", "recession", "liquidation",
        "liquidations", "default", "sanction", "sanctions", "collapse",
        "fraud", "warning", "downgrade", "hike", "hikes", "tightening",
        "selloff", "slump", "fear", "panic", "investigation", "halt",
        "delaying", "delays",
    }
)

_HIGH_RISK_TERMS: frozenset[str] = frozenset(
    {
        "hack", "hacked", "exploit", "bankruptcy", "insolvent", "default",
        "war", "sanctions", "fomc", "cpi", "inflation", "fed", "ecb",
        "emergency", "depeg", "halted", "shutdown", "indictment", "crash",
    }
)

_ASSET_KEYWORDS: dict[str, frozenset[str]] = {
    "CRYPTO": frozenset({"btc", "bitcoin", "eth", "ethereum", "sol", "solana", "crypto", "binance", "defi", "stablecoin", "usdt"}),
    "GOLD": frozenset({"gold", "xau", "xauusd", "bullion", "precious", "silver"}),
    "FX": frozenset({"usd", "eur", "eurusd", "gbp", "jpy", "forex", "fx", "dollar", "dxy", "currency", "fed", "ecb"}),
    "STOCKS": frozenset({"sp500", "nasdaq", "dow", "stock", "stocks", "equities", "earnings", "nvda", "aapl", "tsla"}),
}


@dataclass(frozen=True, slots=True)
class NewsItem:
    """Normalized news headline/article record."""

    title: str
    source: str
    published_at: datetime
    summary: str = ""
    url: str = ""

    def __post_init__(self) -> None:
        title = str(self.title).strip()
        if not title:
            raise ValueError("news title cannot be empty")
        source = str(self.source).strip()
        if not source:
            raise ValueError("news source cannot be empty")
        if not isinstance(self.published_at, datetime) or self.published_at.utcoffset() is None:
            raise ValueError("published_at must be a timezone-aware datetime")
        object.__setattr__(self, "title", title)
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "summary", str(self.summary).strip())
        object.__setattr__(self, "url", str(self.url).strip())


@dataclass(frozen=True, slots=True)
class NewsSignalAssessment:
    """Deterministic advisory assessment of a single NewsItem."""

    item: NewsItem
    sentiment: SentimentLabel
    score: float
    risk_level: RiskLevel
    asset_classes: tuple[str, ...]
    matched_bullish: tuple[str, ...] = field(default_factory=tuple)
    matched_bearish: tuple[str, ...] = field(default_factory=tuple)
    matched_risk_terms: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.item.title,
            "source": self.item.source,
            "published_at": self.item.published_at.isoformat(),
            "url": self.item.url,
            "sentiment": self.sentiment,
            "score": round(self.score, 4),
            "risk_level": self.risk_level,
            "asset_classes": list(self.asset_classes),
            "matched_bullish": list(self.matched_bullish),
            "matched_bearish": list(self.matched_bearish),
            "matched_risk_terms": list(self.matched_risk_terms),
        }


@dataclass(frozen=True, slots=True)
class MarketNewsBriefing:
    """Aggregated advisory news & macro risk briefing across a batch of items."""

    generated_at: datetime
    total_items: int
    overall_sentiment: SentimentLabel
    average_score: float
    overall_risk_level: RiskLevel
    asset_breakdown: dict[str, int]
    assessments: tuple[NewsSignalAssessment, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at.isoformat(),
            "total_items": self.total_items,
            "overall_sentiment": self.overall_sentiment,
            "average_score": round(self.average_score, 4),
            "overall_risk_level": self.overall_risk_level,
            "asset_breakdown": dict(self.asset_breakdown),
            "assessments": [a.to_dict() for a in self.assessments],
        }

    def format_summary(self) -> str:
        lines = [
            f"ATLAS Advisory News Briefing | items={self.total_items} | "
            f"sentiment={self.overall_sentiment} ({self.average_score:+.2f}) | "
            f"macro_risk={self.overall_risk_level}",
            f"Generated at: {self.generated_at.isoformat()}",
        ]
        if self.asset_breakdown:
            tags = ", ".join(f"{k}={v}" for k, v in sorted(self.asset_breakdown.items()))
            lines.append(f"Asset Coverage: {tags}")
        for idx, a in enumerate(self.assessments[:10], start=1):
            assets = ",".join(a.asset_classes) if a.asset_classes else "GENERAL"
            lines.append(
                f"  {idx}. [{a.sentiment} {a.score:+.2f} | RISK:{a.risk_level} | {assets}] "
                f"{a.item.title} ({a.item.source})"
            )
        return "\n".join(lines)


def _tokenize(text: str) -> list[str]:
    return _WORD_RE.findall(text.lower())


def assess_news_item(item: NewsItem) -> NewsSignalAssessment:
    """Score a single NewsItem deterministically."""
    if not isinstance(item, NewsItem):
        raise TypeError("item must be a NewsItem")

    combined_text = f"{item.title} {item.summary}".lower()
    tokens = set(_tokenize(combined_text))

    bull_hits: set[str] = set(tokens & _BULLISH_TERMS)
    bear_hits: set[str] = set(tokens & _BEARISH_TERMS)

    for phrase in _BEARISH_PHRASES:
        if phrase in combined_text:
            bear_hits.add(phrase)
            # Prevent phrases like "delaying rate cuts" from being misread as bullish
            if phrase.startswith("delay") and "cuts" in bull_hits:
                bull_hits.discard("cuts")

    for phrase in _BULLISH_PHRASES:
        if phrase in combined_text:
            if not any(phrase in b for b in bear_hits):
                bull_hits.add(phrase)

    bullish = tuple(sorted(bull_hits))
    bearish = tuple(sorted(bear_hits))
    risk_hits = tuple(sorted(tokens & _HIGH_RISK_TERMS))

    total_hits = len(bullish) + len(bearish)
    if total_hits == 0:
        score = 0.0
    else:
        score = (len(bullish) - len(bearish)) / total_hits

    if score >= 0.2:
        sentiment: SentimentLabel = "BULLISH"
    elif score <= -0.2:
        sentiment = "BEARISH"
    else:
        sentiment = "NEUTRAL"

    if len(risk_hits) >= 2 or (len(risk_hits) == 1 and len(bearish) >= 1):
        risk_level: RiskLevel = "HIGH"
    elif len(risk_hits) == 1 or len(bearish) >= 2:
        risk_level = "ELEVATED"
    else:
        risk_level = "LOW"

    assets = tuple(
        sorted(
            asset
            for asset, keywords in _ASSET_KEYWORDS.items()
            if tokens & keywords
        )
    )

    return NewsSignalAssessment(
        item=item,
        sentiment=sentiment,
        score=score,
        risk_level=risk_level,
        asset_classes=assets,
        matched_bullish=bullish,
        matched_bearish=bearish,
        matched_risk_terms=risk_hits,
    )


def build_news_briefing(
    items: Sequence[NewsItem],
    *,
    generated_at: datetime | None = None,
) -> MarketNewsBriefing:
    """Aggregate multiple NewsItems into a deterministic MarketNewsBriefing."""
    now = generated_at or datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("generated_at must be a timezone-aware datetime")

    assessments = tuple(assess_news_item(item) for item in items)
    total = len(assessments)

    if total == 0:
        return MarketNewsBriefing(
            generated_at=now,
            total_items=0,
            overall_sentiment="NEUTRAL",
            average_score=0.0,
            overall_risk_level="LOW",
            asset_breakdown={},
            assessments=(),
        )

    avg_score = sum(a.score for a in assessments) / total
    if avg_score >= 0.15:
        overall_sentiment: SentimentLabel = "BULLISH"
    elif avg_score <= -0.15:
        overall_sentiment = "BEARISH"
    else:
        overall_sentiment = "NEUTRAL"

    if any(a.risk_level == "HIGH" for a in assessments):
        overall_risk: RiskLevel = "HIGH"
    elif any(a.risk_level == "ELEVATED" for a in assessments):
        overall_risk = "ELEVATED"
    else:
        overall_risk = "LOW"

    breakdown: dict[str, int] = {}
    for a in assessments:
        for asset in a.asset_classes:
            breakdown[asset] = breakdown.get(asset, 0) + 1

    return MarketNewsBriefing(
        generated_at=now,
        total_items=total,
        overall_sentiment=overall_sentiment,
        average_score=avg_score,
        overall_risk_level=overall_risk,
        asset_breakdown=breakdown,
        assessments=assessments,
    )


def parse_rss_xml(
    xml_text: str,
    *,
    source: str,
    fallback_time: datetime | None = None,
) -> tuple[NewsItem, ...]:
    """Parse standard RSS 2.0 XML into immutable NewsItem records (pure, no network)."""
    if not isinstance(xml_text, str) or not xml_text.strip():
        raise ValueError("xml_text must be a non-empty XML string")

    default_dt = fallback_time or datetime.now(timezone.utc)
    if default_dt.utcoffset() is None:
        raise ValueError("fallback_time must be timezone-aware")

    root = ET.fromstring(xml_text)
    items: list[NewsItem] = []

    for node in root.findall(".//item"):
        title = (node.findtext("title") or "").strip()
        if not title:
            continue
        summary = (node.findtext("description") or "").strip()
        url = (node.findtext("link") or "").strip()
        pub_raw = (node.findtext("pubDate") or "").strip()

        published_at = default_dt
        if pub_raw:
            try:
                parsed = parsedate_to_datetime(pub_raw)
                published_at = (
                    parsed.replace(tzinfo=timezone.utc)
                    if parsed.utcoffset() is None
                    else parsed.astimezone(timezone.utc)
                )
            except Exception:
                published_at = default_dt

        items.append(
            NewsItem(
                title=title,
                source=source,
                published_at=published_at,
                summary=summary,
                url=url,
            )
        )

    return tuple(items)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.news.analyzer",
        description="Read-only advisory news & macro risk analyzer for ATLAS.",
    )
    parser.add_argument(
        "--headline",
        action="append",
        required=True,
        help="Headline text to score (can be passed multiple times).",
    )
    parser.add_argument("--source", type=str, default="manual", help="Source label (default: manual).")
    parser.add_argument("--json", action="store_true", help="Emit strict JSON output.")
    args = parser.parse_args(argv)

    now = datetime.now(timezone.utc)
    items = [
        NewsItem(title=h, source=args.source, published_at=now)
        for h in args.headline
    ]
    briefing = build_news_briefing(items, generated_at=now)

    if args.json:
        print(json.dumps(briefing.to_dict(), indent=2, allow_nan=False))
    else:
        print(briefing.format_summary())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())