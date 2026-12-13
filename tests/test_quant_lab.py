from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path

import pandas as pd
import pytest

from app.analysis.experiment_store import ResearchExperimentStore
from app.analysis.indicators import calculate_indicators, drop_warmup_rows
from app.analysis.multi_asset_lab import run_multi_asset_lab
from app.analysis.quant_report import (
    build_quant_lab_report,
    render_html_dashboard,
    run_monte_carlo_bootstrap,
    write_html_report,
)
from app.analysis.strategy_library import (
    MeanReversionStrategy,
    MomentumPullbackStrategy,
    TrendBreakoutStrategy,
    build_default_candidate_suite,
    research_strategy_factories,
    run_strategy_tournament,
)
from app.analysis.walk_forward import WalkForwardConfig
from app.news.analyzer import (
    NewsItem,
    assess_news_item,
    build_news_briefing,
    parse_rss_xml,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TS = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)


def _oscillating_ohlcv(count: int = 180, base: float = 100.0) -> pd.DataFrame:
    rows = []
    price = base
    for i in range(count):
        wave = math.sin(i * 0.17) * 0.45 + (0.22 if i % 2 == 0 else -0.19)
        price = max(10.0, price + wave)
        close = max(5.0, price + 0.15 * math.cos(i * 0.23))
        high = max(price, close) + 0.85
        low = max(1.0, min(price, close) - 0.85)
        rows.append(
            {
                "timestamp": TS + timedelta(minutes=i),
                "open": price,
                "high": high,
                "low": low,
                "close": close,
                "volume": 120.0 + (i % 9) * 20.0,
            }
        )
    return pd.DataFrame(rows)


@pytest.mark.parametrize(
    "relative_path",
    [
        "app/analysis/strategy_library.py",
        "app/analysis/experiment_store.py",
        "app/analysis/quant_report.py",
        "app/analysis/multi_asset_lab.py",
        "app/news/analyzer.py",
    ],
)
def test_new_modules_never_import_trading_risk_or_live_strategy(relative_path: str) -> None:
    source = (PROJECT_ROOT / relative_path).read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = ("app.trading", "app.risk", "app.strategy")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden), f"{relative_path} imports {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(forbidden), f"{relative_path} imports from {node.module}"


def test_new_strategies_are_strictly_causal_and_handle_nan_safely() -> None:
    raw = _oscillating_ohlcv(160)
    featured = drop_warmup_rows(calculate_indicators(raw))
    pivot = len(featured) // 2

    mutated = featured.copy()
    mutated.loc[pivot + 1 :, "close"] = 999_999.0
    mutated.loc[pivot + 1 :, "high"] = 1_000_000.0

    strategies = [
        TrendBreakoutStrategy(lookback=10),
        MeanReversionStrategy(),
        MomentumPullbackStrategy(),
    ]

    for strat in strategies:
        sig_clean = strat.generate_signal("BTCUSDT", featured.iloc[: pivot + 1])
        sig_mutated = strat.generate_signal("BTCUSDT", mutated.iloc[: pivot + 1])
        assert sig_clean == sig_mutated

        nan_row = featured.iloc[: pivot + 1].copy()
        nan_row.loc[nan_row.index[-1], "rsi_14"] = float("nan")
        nan_row.loc[nan_row.index[-1], "ema_9"] = float("nan")
        assert strat.generate_signal("BTCUSDT", nan_row).action == "HOLD"


def test_strategy_library_factories_and_tournament_run_end_to_end() -> None:
    factories = research_strategy_factories()
    assert {"rule_based", "trend_breakout", "mean_reversion", "momentum_pullback"} <= set(factories)

    suite = build_default_candidate_suite()
    assert len(suite) == 6

    outcome = run_strategy_tournament(
        symbol="BTCUSDT",
        timeframe="1m",
        raw_frame=_oscillating_ohlcv(180),
        walk_forward_config=WalkForwardConfig(
            train_bars=60, test_bars=20, step_bars=20,
            minimum_train_trades=0, minimum_test_trades=0,
        ),
        evaluation_time=TS + timedelta(minutes=181),
    )
    assert outcome.data_quality.passed is True
    assert outcome.batch_result is not None
    assert outcome.batch_result.total_candidates == 6
    assert outcome.batch_result.failed_candidates == 0
    assert json.dumps(outcome.to_dict(), allow_nan=False)


def test_experiment_store_refuses_atlas_db_and_persists_idempotently(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="atlas.db"):
        ResearchExperimentStore(tmp_path / "atlas.db")

    store = ResearchExperimentStore(tmp_path / "research_experiments.db")
    outcome = run_strategy_tournament(
        symbol="ETHUSDT",
        timeframe="1m",
        raw_frame=_oscillating_ohlcv(180),
        walk_forward_config=WalkForwardConfig(
            train_bars=60, test_bars=20, step_bars=20,
            minimum_train_trades=0, minimum_test_trades=0,
        ),
        evaluation_time=TS + timedelta(minutes=181),
    )

    run_id_1 = store.record_outcome(outcome)
    run_id_2 = store.record_outcome(outcome)
    assert run_id_1 == run_id_2
    assert len(store.recent_runs(symbol="ETHUSDT")) == 1
    assert len(store.leaderboard(symbol="ETHUSDT")) == 6
    assert "ATLAS Research Leaderboard" in store.export_markdown_report(symbol="ETHUSDT")


def test_quant_report_monte_carlo_resample_regime_and_html(tmp_path: Path) -> None:
    report = build_quant_lab_report(
        symbol="BTCUSDT",
        timeframe="1m",
        raw_frame=_oscillating_ohlcv(220),
        walk_forward_config=WalkForwardConfig(
            train_bars=60, test_bars=20, step_bars=20,
            minimum_train_trades=0, minimum_test_trades=0,
        ),
        mc_simulations=200,
        mc_seed=99,
        evaluation_time=TS + timedelta(minutes=221),
    )
    assert len(report.friction_audits) == 6
    assert len(report.monte_carlo) == 6
    assert report.regime is not None

    first_bt = report.tournament.batch_result.results[0].backtest_result
    mc_a = run_monte_carlo_bootstrap("c1", first_bt, simulations=200, seed=99)
    mc_b = run_monte_carlo_bootstrap("c1", first_bt, simulations=200, seed=99)
    assert mc_a == mc_b

    resampled_report = build_quant_lab_report(
        symbol="BTCUSDT",
        timeframe="1m",
        resample_to="5m",
        raw_frame=_oscillating_ohlcv(1500),
        walk_forward_config=WalkForwardConfig(
            train_bars=30, test_bars=10, step_bars=10,
            minimum_train_trades=0, minimum_test_trades=0,
        ),
        mc_simulations=100,
        mc_seed=7,
        evaluation_time=TS + timedelta(minutes=1501),
    )
    assert resampled_report.timeframe == "5m"
    assert resampled_report.resample_meta is not None
    assert resampled_report.resample_meta["output_rows"] == 300

    html_doc = render_html_dashboard(report)
    assert "ATLAS Quant Research Lab" in html_doc
    assert "Market Regime" in html_doc
    assert "<svg" in html_doc

    with pytest.raises(ValueError, match="database"):
        write_html_report(report, tmp_path / "atlas.db")

    saved = write_html_report(report, tmp_path / "out.html")
    assert saved.exists()


def test_multi_asset_lab_rejects_bare_string_and_summarizes_symbols(monkeypatch, tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        run_multi_asset_lab(symbols="BTCUSDT")

    frames_1m = {
        "BTCUSDT": _oscillating_ohlcv(1500, base=100.0),
        "ETHUSDT": _oscillating_ohlcv(1500, base=50.0),
    }

    def fake_prepare(*, symbol, timeframe, raw_frame=None, resample_to=None):
        src = raw_frame if raw_frame is not None else frames_1m[symbol]
        if resample_to:
            from app.analysis.resampler import resample_ohlcv

            r = resample_ohlcv(src, source_timeframe=timeframe, target_timeframe=resample_to)
            return r.frame, resample_to, {"output_rows": r.output_rows}
        return src, timeframe, None

    monkeypatch.setattr("app.analysis.multi_asset_lab.prepare_frame_with_optional_resample", fake_prepare)
    store = ResearchExperimentStore(tmp_path / "lab_runs.db")
    res = run_multi_asset_lab(
        symbols=["BTCUSDT", "ETHUSDT"],
        timeframe="1m",
        resample_to="5m",
        walk_forward_config=WalkForwardConfig(
            train_bars=30, test_bars=10, step_bars=10,
            minimum_train_trades=0, minimum_test_trades=0,
        ),
        evaluation_time=TS + timedelta(minutes=1501),
        store=store,
    )
    assert res.total_symbols == 2
    assert res.timeframe == "5m"
    assert res.quality_passed_count == 2
    assert len(store.recent_runs()) == 2
    assert "# ATLAS Multi-Asset Tournament Summary (5m)" in res.format_markdown_table()


def test_news_analyzer_scores_macro_phrases_sentiment_risk_and_rss() -> None:
    rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Feed</title>
      <item>
        <title>Bitcoin ETF institutional inflows surge to record high</title>
        <description>Strong BTC adoption continues</description>
        <pubDate>Sat, 12 Dec 2026 18:00:00 +0000</pubDate>
      </item>
      <item>
        <title>Fed warns of persistent CPI inflation delaying rate cuts</title>
        <description>Hawkish tone weighs on risk assets</description>
        <pubDate>Sat, 12 Dec 2026 19:00:00 +0000</pubDate>
      </item>
    </channel></rss>
    """
    items = parse_rss_xml(rss, source="test_rss", fallback_time=TS)
    assert len(items) == 2

    a0 = assess_news_item(items[0])
    a1 = assess_news_item(items[1])
    assert a0.sentiment == "BULLISH"
    assert "CRYPTO" in a0.asset_classes
    assert a1.sentiment == "BEARISH"
    assert a1.risk_level == "HIGH"

    briefing = build_news_briefing(items, generated_at=TS)
    assert briefing.overall_risk_level == "HIGH"
    assert json.dumps(briefing.to_dict(), allow_nan=False)