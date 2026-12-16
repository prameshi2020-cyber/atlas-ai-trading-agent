from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path

import pandas as pd
import pytest

from app.analysis.history_loader import load_ohlcv_file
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


def test_research_briefing_cli_rejects_database_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The CLI must fail closed (SystemExit via argparse or ValueError) on DB paths."""
    from app.analysis.research_briefing import main as cli_main

    csv_path = tmp_path / "btc.csv"
    csv_path.write_text(
        "timestamp,open,high,low,close,volume\n"
        + "\n".join(
            f"{(BASE_TS + timedelta(hours=i)).isoformat()},{100.0 + i},{101.0 + i},{99.0 + i},{100.5 + i},{500.0}"
            for i in range(140)
        ),
        encoding="utf-8",
    )
    asset_arg = f"BTCUSDT:CRYPTO:1h:{csv_path}"

    # Writing the briefing output into any database file is forbidden.
    db_out = tmp_path / "out.sqlite"
    with pytest.raises((ValueError, SystemExit)):
        cli_main(
            [
                "--asset", asset_arg,
                "--format", "json",
                "--output", str(db_out),
            ]
        )
    assert not db_out.exists()


def test_research_briefing_cli_end_to_end_json_and_markdown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Full CLI run: local CSV -> bundle -> briefing -> markdown/json output."""
    from app.analysis.research_briefing import main as cli_main

    csv_path = tmp_path / "btc_hourly.csv"
    csv_path.write_text(
        "timestamp,open,high,low,close,volume\n"
        + "\n".join(
            f"{(BASE_TS + timedelta(hours=i)).isoformat()},{70000.0 + i},{70100.0 + i},{69900.0 + i},{70050.0 + i},{800.0}"
            for i in range(140)
        ),
        encoding="utf-8",
    )

    # Sanity: the loader validates the file before the CLI touches it.
    assert len(load_ohlcv_file(csv_path)) == 140

    argv = [
        "--asset", f"BTCUSDT:CRYPTO:1h:{csv_path}",
        "--headline", "Bitcoin ETF inflows surge on strong institutional adoption",
        "--headline", "Bitcoin accumulation steady as funding stays calm",
        "--news-source", "research_desk",
        "--format", "markdown",
    ]
    assert cli_main(argv) == 0
    md = capsys.readouterr().out
    assert "ATLAS Unified Multi-Asset & Macro Research Briefing" in md
    assert "BTCUSDT" in md
    assert "CRYPTO" in md

    out_json = tmp_path / "briefing.json"
    argv_json = [
        "--asset", f"BTCUSDT:CRYPTO:1h:{csv_path}",
        "--headline", "Bitcoin ETF inflows surge",
        "--format", "json",
        "--output", str(out_json),
    ]
    assert cli_main(argv_json) == 0
    capsys.readouterr()  # discard stdout

    assert out_json.exists()
    parsed = json.loads(json.dumps(json.loads(out_json.read_text(encoding="utf-8")), allow_nan=False))
    assert parsed["advisory_only"] is True
    assert parsed["news_filtering"]["included_news_count"] == 1
    summaries = {row["asset_class"]: row for row in parsed["asset_class_summaries"]}
    assert "CRYPTO" in summaries


def _write_news_fixtures(tmp_path: Path, eval_time: datetime) -> tuple[Path, Path]:
    """Create one RSS .xml file and one .json news file with mixed publish times."""
    # The CLI stamps its briefing clock with the real wall clock, so anchor
    # relative offsets to datetime.now(timezone.utc) to stay deterministic.
    eval_time = datetime.now(timezone.utc)
    fresh_iso = (eval_time - timedelta(hours=2)).isoformat()
    stale_iso = (eval_time - timedelta(hours=72)).isoformat()
    future_iso = (eval_time + timedelta(hours=1)).isoformat()

    rss_path = tmp_path / "macro_wire.xml"
    rss_path.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>Bullion demand rises as gold ETF sees steady inflows</title>
            <pubDate>Fresh-2h marker</pubDate>
          </item>
        </channel></rss>""",
        encoding="utf-8",
    )
    json_path = tmp_path / "desk_notes.json"
    json_path.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "title": "Bitcoin adoption gains as institutional accumulation grows",
                        "source": "desk",
                        "published_at": fresh_iso,
                        "summary": "net inflows observed across crypto funds",
                    },
                    {
                        "title": "Old bitcoin rally from three days ago",
                        "source": "archive",
                        "published_at": stale_iso,
                    },
                    {
                        "title": "Future headline leakage: major exchange hack and crash",
                        "source": "leak",
                        "published_at": future_iso,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    return rss_path, json_path


def test_cli_loads_xml_and_json_news_files_with_age_filtering(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--news-file (.xml + .json) and --max-news-age-hours filter causally."""
    from app.analysis.research_briefing import main as cli_main

    count = 140
    csv_path = tmp_path / "btc.csv"
    csv_path.write_text(
        "timestamp,open,high,low,close,volume\n"
        + "\n".join(
            f"{(BASE_TS + timedelta(hours=i)).isoformat()},{70000.0 + i},{70100.0 + i},{69900.0 + i},{70050.0 + i},{800.0}"
            for i in range(count)
        ),
        encoding="utf-8",
    )
    rss_path, json_path = _write_news_fixtures(tmp_path, eval_time=BASE_TS)

    out_json = tmp_path / "briefing_news.json"
    argv = [
        "--asset", f"BTCUSDT:CRYPTO:1h:{csv_path}",
        "--news-file", str(rss_path),
        "--news-file", str(json_path),
        "--max-news-age-hours", "24.0",
        "--format", "json",
        "--output", str(out_json),
    ]
    assert cli_main(argv) == 0
    capsys.readouterr()

    parsed = json.loads(json.dumps(json.loads(out_json.read_text(encoding="utf-8")), allow_nan=False))
    nf = parsed["news_filtering"]
    # Future headline (leak, +1h) must be excluded and counted; stale headline
    # (archive, -72h > 24h) must be excluded as stale.
    assert nf["excluded_future_news_count"] == 1
    assert nf["excluded_stale_news_count"] == 1
    # Included: RSS gold item + fresh JSON bitcoin item.
    assert nf["included_news_count"] == 2
    titles = [a["title"] for a in parsed["news_briefing"]["assessments"]]
    assert all("Future headline leakage" not in t for t in titles)
    assert all("Old bitcoin rally" not in t for t in titles)
    assert any("Bullion" in t for t in titles)
    assert any("Bitcoin adoption" in t for t in titles)

    # JSON monkeypatched clock is not used here; real now() means published_at
    # of RSS items default to the run-time 'now' fallback in parse_rss_xml.
    classes = {row["asset_class"] for row in parsed["asset_class_summaries"]}
    assert "CRYPTO" in classes


def test_cli_news_file_fails_closed_on_db_and_missing_files(tmp_path: Path) -> None:
    """--news-file must refuse DB paths and missing files without partial output."""
    from app.analysis.research_briefing import main as cli_main

    csv_path = tmp_path / "btc.csv"
    csv_path.write_text(
        "timestamp,open,high,low,close,volume\n"
        + "\n".join(
            f"{(BASE_TS + timedelta(hours=i)).isoformat()},{70000.0 + i},{70100.0 + i},{69900.0 + i},{70050.0 + i},{800.0}"
            for i in range(140)
        ),
        encoding="utf-8",
    )
    asset_arg = ["--asset", f"BTCUSDT:CRYPTO:1h:{csv_path}", "--format", "json"]

    db_news = tmp_path / "atlas_news.db"
    db_news.write_bytes(b"")
    with pytest.raises((ValueError, SystemExit)):
        cli_main(asset_arg + ["--news-file", str(db_news)])

    missing_news = tmp_path / "no_such_news.json"
    with pytest.raises((ValueError, FileNotFoundError, SystemExit)):
        cli_main(asset_arg + ["--news-file", str(missing_news)])

    # Also verify the helper directly for precise error types.
    from app.analysis.research_briefing import _load_news_items_from_file

    with pytest.raises(ValueError, match="database"):
        _load_news_items_from_file(str(db_news), fallback_time=BASE_TS)
    with pytest.raises(FileNotFoundError):
        _load_news_items_from_file(str(missing_news), fallback_time=BASE_TS)

def test_unified_research_briefing_includes_per_timeframe_meta_labeling_digest() -> None:
    count = 320
    btc = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="BTCUSDT", asset_class="CRYPTO", native_timeframe="1h"),
        chunks=[_make_trending_frame(count=count, base_price=70000.0, drift=0.0015, amp=0.008)],
    )
    eth = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="ETHUSDT", asset_class="CRYPTO", native_timeframe="1h"),
        chunks=[_make_trending_frame(count=count, base_price=3500.0, drift=-0.0010, amp=0.007)],
    )
    eval_time = BASE_TS + timedelta(hours=count)

    briefing = build_unified_research_briefing(
        bundles=[btc, eth],
        generated_at=eval_time,
        include_meta_labeling=True,
        meta_labeling_min_train=6,
        meta_labeling_threshold=0.55,
    )

    assert len(briefing.meta_labeling_digests) == 1
    digest = briefing.meta_labeling_digests[0]
    assert digest["mode"] == "read_only_advisory"
    assert digest["execution_authority"] == "none"
    assert digest["timeframe"] == "1h"
    assert digest["status"] == "ok"

    parsed = json.loads(json.dumps(briefing.to_dict(), allow_nan=False))
    assert len(parsed["meta_labeling_digests"]) == 1
    assert parsed["meta_labeling_digests"][0]["timeframe"] == "1h"

    md = briefing.format_markdown()
    assert "## 5. Offline Meta-Labeling Advisory Digest (Read-Only)" in md
    assert "`1h`" in md


def test_cli_meta_labeling_flags_and_fail_closed_validation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from app.analysis.research_briefing import main as cli_main

    frame = _make_trending_frame(count=300, base_price=65000.0, drift=0.0012, amp=0.008)
    csv_path = tmp_path / "BTCUSDT_1h.csv"
    frame.to_csv(csv_path, index=False)

    assert (
        cli_main(
            [
                "--asset",
                f"BTCUSDT:CRYPTO:1h:{csv_path}",
                "--include-meta-labeling",
                "--meta-labeling-min-train",
                "4",
                "--format",
                "json",
            ]
        )
        == 0
    )
    out_payload = json.loads(capsys.readouterr().out)
    assert len(out_payload["meta_labeling_digests"]) == 1
    assert out_payload["meta_labeling_digests"][0]["execution_authority"] == "none"

    # Pre-computed JSON digest file works
    digest_file = tmp_path / "ml_digest.json"
    digest_file.write_text(
        json.dumps({"advisory_digest": out_payload["meta_labeling_digests"][0]}),
        encoding="utf-8",
    )
    assert (
        cli_main(
            [
                "--asset",
                f"BTCUSDT:CRYPTO:1h:{csv_path}",
                "--meta-labeling-file",
                str(digest_file),
                "--format",
                "markdown",
            ]
        )
        == 0
    )
    md = capsys.readouterr().out
    assert "## 5. Offline Meta-Labeling Advisory Digest (Read-Only)" in md

    # Database extensions and non-advisory payloads fail closed
    db_path = tmp_path / "forbidden.db"
    db_path.write_bytes(b"")
    with pytest.raises((ValueError, SystemExit)):
        cli_main(
            [
                "--asset",
                f"BTCUSDT:CRYPTO:1h:{csv_path}",
                "--meta-labeling-file",
                str(db_path),
            ]
        )

    bad_digest = tmp_path / "bad_digest.json"
    bad_digest.write_text(
        json.dumps({"execution_authority": "live", "headline": "bad"}),
        encoding="utf-8",
    )
    with pytest.raises((ValueError, SystemExit)):
        cli_main(
            [
                "--asset",
                f"BTCUSDT:CRYPTO:1h:{csv_path}",
                "--meta-labeling-file",
                str(bad_digest),
            ]
        )

