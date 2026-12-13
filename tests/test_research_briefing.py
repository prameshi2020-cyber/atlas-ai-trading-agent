from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path

import pandas as pd
import pytest

from app.analysis.multi_asset_history import AssetInstrumentSpec, build_multi_asset_bundle
from app.analysis.research_briefing import build_unified_research_briefing
from app.news.analyzer import NewsItem

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASE_TS = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)


def _make_trending_frame(
    *,
    count: int,
    base_price: float,
    drift: float,
    amp: float,
    step_minutes: int = 60,
) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    price = base_price
    for i in range(count):
        price = max(1.0, price * (1.0 + drift + amp * math.sin(i * 0.23)))
        close = max(1.0, price * (1.0 + amp * 0.2 * math.cos(i * 0.19)))
        high = max(price, close) * (1.0 + abs(amp) * 0.8)
        low = max(0.5, min(price, close) * (1.0 - abs(amp) * 0.8))
        rows.append(
            {
                "timestamp": BASE_TS + timedelta(minutes=i * step_minutes),
                "open": price,
                "high": high,
                "low": low,
                "close": close,
                "volume": 300.0 + (i % 6) * 35.0,
            }
        )
    return pd.DataFrame(rows)


def test_research_briefing_ast_import_boundary() -> None:
    source = (PROJECT_ROOT / "app/analysis/research_briefing.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = (
        "app.trading",
        "app.risk",
        "app.strategy",
        "requests",
        "httpx",
        "aiohttp",
        "ccxt",
        "socket",
        "urllib.request",
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden), f"forbidden import {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(forbidden), f"forbidden import from {node.module}"


def test_unified_research_briefing_combines_four_asset_classes_correlation_and_news() -> None:
    count = 140
    btc = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="BTCUSDT", asset_class="CRYPTO", native_timeframe="1h"),
        chunks=[_make_trending_frame(count=count, base_price=70000.0, drift=0.0025, amp=0.003)],
    )
    gold = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="XAUUSD", asset_class="GOLD", native_timeframe="1h"),
        chunks=[_make_trending_frame(count=count, base_price=2500.0, drift=0.0012, amp=0.0015)],
    )
    eur = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="EURUSD", asset_class="FX", native_timeframe="1h"),
        chunks=[_make_trending_frame(count=count, base_price=1.10, drift=-0.0012, amp=0.0015)],
    )
    aapl = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="AAPL", asset_class="STOCKS", native_timeframe="1h"),
        chunks=[_make_trending_frame(count=count, base_price=230.0, drift=0.0018, amp=0.002)],
    )

    eval_time = BASE_TS + timedelta(hours=count)
    news = [
        NewsItem(
            title="Bitcoin ETF net inflows surge on strong institutional adoption",
            source="wire",
            published_at=eval_time - timedelta(hours=2),
        ),
        NewsItem(
            title="Emergency FOMC sanctions warning triggers sharp FX dollar panic",
            source="macro",
            published_at=eval_time - timedelta(hours=1),
        ),
    ]

    briefing = build_unified_research_briefing(
        bundles=[btc, gold, eur, aapl],
        news_items=news,
        generated_at=eval_time,
        min_aligned_bars=50,
    )

    assert briefing.portfolio_risk_posture == "HIGH_ALERT"
    assert briefing.correlation_report is not None
    assert len(briefing.correlation_report.pairs) == 6
    assert briefing.news_briefing.total_items == 2
    assert briefing.excluded_future_news_count == 0
    assert briefing.excluded_stale_news_count == 0

    by_class = {row.asset_class: row for row in briefing.asset_class_summaries}
    assert set(by_class.keys()) == {"CRYPTO", "GOLD", "FX", "STOCKS"}
    assert by_class["CRYPTO"].advisory_stance == "ALIGNED_BULLISH"
    assert by_class["FX"].advisory_stance == "DEFENSIVE_HIGH_RISK"
    assert by_class["GOLD"].news_sentiment == "NO_NEWS"

    md = briefing.format_markdown()
    assert "# ATLAS Unified Multi-Asset & Macro Research Briefing" in md
    assert "Advisory Notice:" in md
    parsed = json.loads(json.dumps(briefing.to_dict(), allow_nan=False))
    assert parsed["advisory_only"] is True


def test_research_briefing_enforces_causality_and_stale_news_filtering() -> None:
    count = 130
    btc = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="BTCUSDT", asset_class="CRYPTO", native_timeframe="1h"),
        chunks=[_make_trending_frame(count=count, base_price=65000.0, drift=0.001, amp=0.002)],
    )
    eval_time = BASE_TS + timedelta(hours=count)

    news = [
        NewsItem(
            title="Old bitcoin rally from three days ago",
            source="archive",
            published_at=eval_time - timedelta(hours=72),
        ),
        NewsItem(
            title="Current bitcoin accumulation remains steady",
            source="desk",
            published_at=eval_time - timedelta(hours=3),
        ),
        NewsItem(
            title="Future headline leakage: major exchange hack and crash",
            source="leak",
            published_at=eval_time + timedelta(minutes=1),
        ),
    ]

    briefing = build_unified_research_briefing(
        bundles=[btc],
        news_items=news,
        generated_at=eval_time,
        max_news_age=timedelta(hours=24),
    )

    assert briefing.correlation_report is None
    assert briefing.news_briefing.total_items == 1
    assert briefing.excluded_future_news_count == 1
    assert briefing.excluded_stale_news_count == 1
    assert briefing.news_briefing.overall_risk_level == "LOW"
    assert briefing.portfolio_risk_posture == "NORMAL_MONITORING"


def test_research_briefing_fails_closed_on_invalid_inputs() -> None:
    count = 130
    btc = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="BTCUSDT", asset_class="CRYPTO", native_timeframe="1h"),
        chunks=[_make_trending_frame(count=count, base_price=65000.0, drift=0.001, amp=0.002)],
    )
    eval_time = BASE_TS + timedelta(hours=count)

    with pytest.raises(ValueError, match="empty"):
        build_unified_research_briefing(bundles=[], generated_at=eval_time)

    with pytest.raises(ValueError, match="duplicate symbol"):
        build_unified_research_briefing(bundles=[btc, btc], generated_at=eval_time)

    with pytest.raises(ValueError, match="timezone-aware"):
        build_unified_research_briefing(
            bundles=[btc],
            generated_at=datetime(2026, 12, 10, 0, 0),
        )

    with pytest.raises(ValueError, match="max_news_age"):
        build_unified_research_briefing(
            bundles=[btc],
            generated_at=eval_time,
            max_news_age=timedelta(minutes=-5),
        )