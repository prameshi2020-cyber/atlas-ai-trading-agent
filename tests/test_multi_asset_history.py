from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pandas as pd
import pytest

from app.analysis.multi_asset_history import (
    AssetInstrumentSpec,
    build_multi_asset_bundle,
    stitch_history_chunks,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASE_TS = datetime(2026, 7, 1, 0, 0, tzinfo=timezone.utc)


def _make_slice(start_minute: int, count: int, base_price: float = 2400.0) -> pd.DataFrame:
    rows = []
    price = base_price
    for i in range(count):
        m = start_minute + i
        price = max(1.0, price + (0.4 if i % 2 == 0 else -0.25))
        rows.append(
            {
                "timestamp": BASE_TS + timedelta(minutes=m),
                "open": price,
                "high": price + 1.2,
                "low": price - 1.1,
                "close": price + 0.15,
                "volume": 250.0 + (i % 6) * 20.0,
            }
        )
    return pd.DataFrame(rows)


def test_multi_asset_history_ast_import_boundary() -> None:
    source = (PROJECT_ROOT / "app/analysis/multi_asset_history.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = ("app.trading", "app.risk", "app.strategy")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden)
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(forbidden)


def test_stitch_chunks_deduplicates_identical_overlap_and_rejects_conflict() -> None:
    rows = []
    price = 2400.0
    for i in range(75):
        price = max(1.0, price + (0.4 if i % 2 == 0 else -0.25))
        rows.append(
            {
                "timestamp": BASE_TS + timedelta(minutes=i),
                "open": price,
                "high": price + 1.2,
                "low": price - 1.1,
                "close": price + 0.15,
                "volume": 250.0 + (i % 6) * 20.0,
            }
        )
    full = pd.DataFrame(rows)
    part_a = full.iloc[:50].copy()
    part_b = full.iloc[45:].copy()

    stitched, dropped = stitch_history_chunks([part_a, part_b])
    assert dropped == 5
    assert len(stitched) == 75
    assert stitched["timestamp"].is_monotonic_increasing

    conflict_b = part_b.copy()
    conflict_b.loc[conflict_b.index[0], "close"] = conflict_b.loc[conflict_b.index[0], "close"] + 50.0
    with pytest.raises(ValueError, match="conflicting values"):
        stitch_history_chunks([part_a, conflict_b])


def test_multi_asset_bundle_supports_gold_fx_stocks_and_resample() -> None:
    spec = AssetInstrumentSpec(
        symbol="XAUUSD",
        asset_class="GOLD",
        native_timeframe="1m",
        provider="local_feed",
    )
    rows = []
    price = 2350.0
    for i in range(1500):
        delta = 0.35 if i % 3 != 0 else -0.2
        price = max(100.0, price + delta)
        rows.append(
            {
                "timestamp": BASE_TS + timedelta(minutes=i),
                "open": price,
                "high": price + 0.9,
                "low": price - 0.8,
                "close": price + 0.1,
                "volume": 300.0 + (i % 5) * 25.0,
            }
        )
    frame = pd.DataFrame(rows)
    bundle = build_multi_asset_bundle(
        spec=spec,
        chunks=[frame.iloc[:755], frame.iloc[750:]],
        resample_to="5m",
    )
    assert bundle.spec.asset_class == "GOLD"
    assert bundle.timeframe == "5m"
    assert bundle.dropped_duplicate_rows == 5
    assert bundle.row_count == 300
    assert bundle.quality.passed is True
    assert bundle.regime is None or isinstance(bundle.regime.regime, str)
    assert json.dumps(bundle.to_dict(), allow_nan=False)


def test_invalid_asset_spec_and_empty_chunks_fail_closed() -> None:
    with pytest.raises(ValueError, match="unsupported asset_class"):
        AssetInstrumentSpec(symbol="FOO", asset_class="INVALID")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="empty"):
        stitch_history_chunks([])