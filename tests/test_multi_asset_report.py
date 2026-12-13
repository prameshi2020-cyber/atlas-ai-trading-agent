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
from app.analysis.multi_asset_report import build_multi_asset_report
from app.analysis.regime import RegimeSnapshot
from app.analysis.research_gate import DataQualityReport

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASE_TS = datetime(2026, 8, 1, 0, 0, tzinfo=timezone.utc)


def _make_wave_frame(count: int, base: float, amp: float) -> pd.DataFrame:
    rows = []
    price = base
    for i in range(count):
        step = math.sin(i * 0.21) * amp + (amp * 0.35 if i % 2 == 0 else -amp * 0.25)
        price = max(5.0, price + step)
        close = max(2.0, price + amp * 0.2 * math.cos(i * 0.19))
        high = max(price, close) + amp * 0.6
        low = max(1.0, min(price, close) - amp * 0.6)
        rows.append(
            {
                "timestamp": BASE_TS + timedelta(minutes=i),
                "open": price,
                "high": high,
                "low": low,
                "close": close,
                "volume": 200.0 + (i % 7) * 25.0,
            }
        )
    return pd.DataFrame(rows)


def test_multi_asset_report_ast_import_boundary() -> None:
    source = (PROJECT_ROOT / "app/analysis/multi_asset_report.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = ("app.trading", "app.risk", "app.strategy")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden)
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(forbidden)


def test_multi_asset_report_rejects_invalid_inputs() -> None:
    with pytest.raises(TypeError):
        build_multi_asset_report("BTCUSDT")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="empty"):
        build_multi_asset_report([])

    with pytest.raises(ValueError, match="timezone-aware"):
        dummy_spec = AssetInstrumentSpec(symbol="BTCUSDT", asset_class="CRYPTO")
        dummy_bundle = build_multi_asset_bundle(
            spec=dummy_spec,
            chunks=[_make_wave_frame(160, base=60000.0, amp=40.0)],
        )
        build_multi_asset_report([dummy_bundle], generated_at=datetime(2026, 8, 1, 0, 0))


def test_multi_asset_report_ranks_volatility_and_renders_markdown_and_json() -> None:
    btc = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="BTCUSDT", asset_class="CRYPTO"),
        chunks=[_make_wave_frame(180, base=60000.0, amp=180.0)],
    )
    gold = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="XAUUSD", asset_class="GOLD"),
        chunks=[_make_wave_frame(180, base=2400.0, amp=2.0)],
    )
    eur = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="EURUSD", asset_class="FX"),
        chunks=[_make_wave_frame(180, base=1.10, amp=0.0005)],
    )

    report = build_multi_asset_report([eur, gold, btc], generated_at=BASE_TS + timedelta(hours=3))
    assert report.total_assets == 3
    assert report.quality_passed_count == 3
    assert report.asset_class_counts == {"CRYPTO": 1, "GOLD": 1, "FX": 1}
    assert report.highest_volatility_symbol is not None
    assert "# ATLAS Multi-Asset Regime & Volatility Comparison" in report.format_markdown_table()
    assert json.dumps(report.to_dict(), allow_nan=False)


def test_multi_asset_report_fails_closed_when_regime_missing_or_quality_blocked() -> None:
    blocked_quality = DataQualityReport(
        symbol="AAPL",
        timeframe="1m",
        passed=False,
        row_count=10,
        duplicate_timestamps=0,
        out_of_order_timestamps=0,
        invalid_ohlc_bars=0,
        non_positive_price_bars=0,
        negative_volume_bars=0,
        zero_volume_bars=0,
        gap_count=0,
        gap_ratio=0.0,
        extreme_jump_bars=0,
        issues=("insufficient rows",),
    )
    blocked_bundle = MultiAssetHistoryBundle(
        spec=AssetInstrumentSpec(symbol="AAPL", asset_class="STOCKS"),
        timeframe="1m",
        frame=pd.DataFrame(),
        quality=blocked_quality,
        chunk_count=1,
        dropped_duplicate_rows=0,
        resample_result=None,
        regime=RegimeSnapshot(
            regime="TRENDING_UP",
            trend_direction="UP",
            atr_pct=1.0,
            ema_spread_pct=0.2,
            volatility_pct=0.8,
            price_vs_sma50_pct=0.5,
            reasons=("synthetic",),
        ),
    )

    report = build_multi_asset_report([blocked_bundle], generated_at=BASE_TS)
    assert report.quality_passed_count == 0
    assert report.highest_volatility_symbol is None
    assert report.rows[0].regime == "UNAVAILABLE"
    assert report.rows[0].atr_pct is None
    assert json.dumps(report.to_dict(), allow_nan=False)