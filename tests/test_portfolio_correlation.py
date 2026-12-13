from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path

import pandas as pd
import pytest

from app.analysis.multi_asset_history import (
    AssetInstrumentSpec,
    MultiAssetHistoryBundle,
    build_multi_asset_bundle,
)
from app.analysis.portfolio_correlation import analyze_portfolio_correlation
from app.analysis.research_gate import DataQualityReport

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASE_TS = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)


def _build_correlated_frame(
    *,
    count: int,
    base_price: float,
    returns: list[float],
    start_ts: datetime = BASE_TS,
    step_minutes: int = 60,
) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    price = base_price
    for i in range(count):
        if i > 0:
            price = max(0.001, price * (1.0 + returns[i - 1]))
        high = price * 1.003
        low = price * 0.997
        rows.append(
            {
                "timestamp": start_ts + timedelta(minutes=i * step_minutes),
                "open": price,
                "high": high,
                "low": low,
                "close": price,
                "volume": 500.0 + (i % 5) * 40.0,
            }
        )
    return pd.DataFrame(rows)


def test_portfolio_correlation_ast_import_boundary() -> None:
    source = (PROJECT_ROOT / "app/analysis/portfolio_correlation.py").read_text(encoding="utf-8")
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


def test_cross_asset_correlation_and_drawdown_overlap_across_four_asset_classes() -> None:
    count = 140
    # Create an oscillating return stream with a clear mid-series drawdown episode
    driver_returns: list[float] = []
    for i in range(count - 1):
        if 40 <= i < 65:
            driver_returns.append(-0.0045 + 0.001 * math.sin(i))
        elif 65 <= i < 95:
            driver_returns.append(0.0040 + 0.001 * math.cos(i))
        else:
            driver_returns.append(0.006 * math.sin(i * 0.31))

    inverse_returns = [-r * 0.85 for r in driver_returns]
    gold_returns = [0.0025 * math.cos(i * 0.27) for i in range(count - 1)]

    btc_bundle = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="BTCUSDT", asset_class="CRYPTO", native_timeframe="1h"),
        chunks=[_build_correlated_frame(count=count, base_price=60000.0, returns=driver_returns)],
    )
    aapl_bundle = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="AAPL", asset_class="STOCKS", native_timeframe="1h"),
        chunks=[_build_correlated_frame(count=count, base_price=220.0, returns=driver_returns)],
    )
    eurusd_bundle = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="EURUSD", asset_class="FX", native_timeframe="1h"),
        chunks=[_build_correlated_frame(count=count, base_price=1.10, returns=inverse_returns)],
    )
    xau_bundle = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="XAUUSD", asset_class="GOLD", native_timeframe="1h"),
        chunks=[_build_correlated_frame(count=count, base_price=2450.0, returns=gold_returns)],
    )

    report = analyze_portfolio_correlation(
        [btc_bundle, aapl_bundle, eurusd_bundle, xau_bundle],
        min_aligned_bars=50,
        drawdown_threshold_pct=1.5,
        generated_at=BASE_TS + timedelta(hours=count + 1),
    )

    assert len(report.asset_summaries) == 4
    assert len(report.pairs) == 6
    assert report.highest_correlation_pair == ("AAPL", "BTCUSDT")
    assert report.lowest_correlation_pair in {("AAPL", "EURUSD"), ("BTCUSDT", "EURUSD")}

    by_pair = {(p.symbol_a, p.symbol_b): p for p in report.pairs}
    btc_aapl = by_pair[("AAPL", "BTCUSDT")]
    assert btc_aapl.pearson_corr is not None and btc_aapl.pearson_corr > 0.99
    assert btc_aapl.diversification_regime == "HIGH_CONCENTRATION"
    assert btc_aapl.drawdown_overlap_pct > 25.0

    btc_eur = by_pair[("BTCUSDT", "EURUSD")]
    assert btc_eur.pearson_corr is not None and btc_eur.pearson_corr < -0.95
    assert btc_eur.diversification_regime == "HEDGING_NEGATIVE"

    md = report.format_markdown_report()
    assert "# ATLAS Cross-Asset Correlation & Drawdown Overlap Report" in md
    assert json.dumps(report.to_dict(), allow_nan=False)


def test_partial_timestamp_overlap_and_zero_variance_json_safety() -> None:
    # Crypto has 180 hourly bars; Stocks overlaps on 100 hourly bars
    rets_full = [0.004 * math.sin(i * 0.25) for i in range(179)]
    crypto_bundle = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="ETHUSDT", asset_class="CRYPTO", native_timeframe="1h"),
        chunks=[_build_correlated_frame(count=180, base_price=3000.0, returns=rets_full)],
    )
    stocks_bundle = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="MSFT", asset_class="STOCKS", native_timeframe="1h"),
        chunks=[
            _build_correlated_frame(
                count=100,
                base_price=420.0,
                returns=rets_full[40:139],
                start_ts=BASE_TS + timedelta(hours=40),
            )
        ],
    )
    # Flat-price synthetic bundle (zero variance) to ensure no NaN leaks into JSON
    flat_rows = [
        {
            "timestamp": BASE_TS + timedelta(hours=i),
            "open": 100.0,
            "high": 100.0,
            "low": 100.0,
            "close": 100.0,
            "volume": 10.0,
        }
        for i in range(140)
    ]
    flat_quality = DataQualityReport(
        symbol="FLATUSD",
        timeframe="1h",
        passed=True,
        row_count=140,
        duplicate_timestamps=0,
        out_of_order_timestamps=0,
        invalid_ohlc_bars=0,
        non_positive_price_bars=0,
        negative_volume_bars=0,
        zero_volume_bars=0,
        gap_count=0,
        gap_ratio=0.0,
        extreme_jump_bars=0,
        issues=(),
    )
    flat_bundle = MultiAssetHistoryBundle(
        spec=AssetInstrumentSpec(symbol="FLATUSD", asset_class="FX", native_timeframe="1h"),
        timeframe="1h",
        frame=pd.DataFrame(flat_rows),
        quality=flat_quality,
        chunk_count=1,
        dropped_duplicate_rows=0,
        resample_result=None,
        regime=None,
    )

    report = analyze_portfolio_correlation(
        [crypto_bundle, stocks_bundle, flat_bundle],
        min_aligned_bars=40,
        generated_at=BASE_TS + timedelta(hours=200),
    )

    by_pair = {(p.symbol_a, p.symbol_b): p for p in report.pairs}
    assert by_pair[("ETHUSDT", "MSFT")].aligned_return_bars == 99
    assert by_pair[("ETHUSDT", "FLATUSD")].pearson_corr is None
    assert by_pair[("ETHUSDT", "FLATUSD")].diversification_regime == "UNDEFINED"
    assert json.dumps(report.to_dict(), allow_nan=False)


def test_portfolio_correlation_fails_closed_on_invalid_inputs() -> None:
    rets = [0.003 * math.cos(i * 0.2) for i in range(129)]
    b1 = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="BTCUSDT", asset_class="CRYPTO", native_timeframe="1h"),
        chunks=[_build_correlated_frame(count=130, base_price=50000.0, returns=rets)],
    )
    # Disjoint timestamps -> 0 aligned bars -> fail closed
    b_disjoint = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="XAUUSD", asset_class="GOLD", native_timeframe="1h"),
        chunks=[
            _build_correlated_frame(
                count=130,
                base_price=2400.0,
                returns=rets,
                start_ts=BASE_TS + timedelta(days=30),
            )
        ],
    )

    with pytest.raises(ValueError, match="at least 2"):
        analyze_portfolio_correlation([b1])

    with pytest.raises(ValueError, match="duplicate symbol"):
        analyze_portfolio_correlation([b1, b1])

    with pytest.raises(ValueError, match="insufficient overlapping return bars"):
        analyze_portfolio_correlation([b1, b_disjoint], min_aligned_bars=20)

    with pytest.raises(ValueError, match="timezone-aware"):
        analyze_portfolio_correlation([b1, b1], generated_at=datetime(2026, 11, 1, 0, 0))

def _write_csv(path: Path, count: int, base_price: float, returns: list[float]) -> Path:
    df = _build_correlated_frame(count=count, base_price=base_price, returns=returns)
    df.to_csv(path, index=False)
    return path


def test_portfolio_correlation_cli_end_to_end_markdown_and_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI over two local CSV files renders Markdown and strict JSON output."""
    from app.analysis.portfolio_correlation import main as cli_main

    common_returns = [0.001 if i % 3 else -0.0008 for i in range(119)]
    csv_a = _write_csv(tmp_path / "btc.csv", 120, 60000.0, common_returns)
    csv_b = _write_csv(tmp_path / "xau.csv", 120, 2400.0, common_returns)

    base_argv = [
        "--asset", f"BTCUSDT:CRYPTO:1h:{csv_a}",
        "--asset", f"XAUUSD:GOLD:1h:{csv_b}",
        "--min-aligned-bars", "50",
    ]

    assert cli_main(base_argv + ["--format", "markdown"]) == 0
    md = capsys.readouterr().out
    assert "ATLAS Cross-Asset Correlation & Drawdown Overlap Report" in md
    assert "BTCUSDT" in md and "XAUUSD" in md

    out_json = tmp_path / "corr.json"
    assert cli_main(base_argv + ["--format", "json", "--output", str(out_json)]) == 0
    capsys.readouterr()

    parsed = json.loads(json.dumps(json.loads(out_json.read_text(encoding="utf-8")), allow_nan=False))
    assert parsed["summary"]["asset_count"] == 2
    assert parsed["summary"]["pair_count"] == 1
    assert parsed["parameters"]["drawdown_threshold_pct"] == 2.0
    assert parsed["parameters"]["high_vol_quantile"] == 0.75


def test_portfolio_correlation_cli_fails_closed_on_insufficient_assets_and_db_output(
    tmp_path: Path,
) -> None:
    """CLI refuses <2 assets and refuses DB-path outputs."""
    from app.analysis.portfolio_correlation import main as cli_main

    csv_a = _write_csv(tmp_path / "btc.csv", 120, 60000.0, [0.001] * 119)
    csv_b = _write_csv(tmp_path / "xau.csv", 120, 2400.0, [0.001] * 119)

    with pytest.raises((ValueError, SystemExit)):
        cli_main(["--asset", f"BTCUSDT:CRYPTO:1h:{csv_a}", "--format", "json"])

    db_out = tmp_path / "report.db"
    with pytest.raises((ValueError, SystemExit)):
        cli_main(
            [
                "--asset", f"BTCUSDT:CRYPTO:1h:{csv_a}",
                "--asset", f"XAUUSD:GOLD:1h:{csv_b}",
                "--format", "json",
                "--output", str(db_out),
            ]
        )
    assert not db_out.exists()
