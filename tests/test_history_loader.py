from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path

import pandas as pd
import pytest

from app.analysis.history_loader import (
    load_multi_asset_bundle_from_files,
    load_ohlcv_file,
    main,
)
from app.analysis.multi_asset_history import AssetInstrumentSpec
from app.analysis.multi_asset_report import build_multi_asset_report

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASE_TS = datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc)


def _generate_rows(count: int, base: float, amp: float) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    price = base
    for i in range(count):
        step = math.sin(i * 0.19) * amp + (amp * 0.3 if i % 2 == 0 else -amp * 0.2)
        price = max(1.0, price + step)
        close = max(0.5, price + amp * 0.15 * math.cos(i * 0.17))
        high = max(price, close) + amp * 0.5
        low = max(0.1, min(price, close) - amp * 0.5)
        rows.append(
            {
                "timestamp": (BASE_TS + timedelta(minutes=i)).isoformat(),
                "open": round(price, 6),
                "high": round(high, 6),
                "low": round(low, 6),
                "close": round(close, 6),
                "volume": round(150.0 + (i % 7) * 20.0, 2),
            }
        )
    return rows


def test_history_loader_ast_import_boundary() -> None:
    source = (PROJECT_ROOT / "app/analysis/history_loader.py").read_text(encoding="utf-8")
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


def test_load_ohlcv_csv_with_aliases_and_json_with_epoch_ms(tmp_path: Path) -> None:
    rows = _generate_rows(20, base=2400.0, amp=1.5)
    csv_path = tmp_path / "xauusd_1m.csv"
    pd.DataFrame(rows).rename(
        columns={
            "timestamp": "Time",
            "open": "Open",
            "high": "High",
            "low": "Low",
            "close": "Close",
            "volume": "Tick_Volume",
        }
    ).to_csv(csv_path, index=False)

    loaded_csv = load_ohlcv_file(csv_path)
    assert list(loaded_csv.columns) == ["timestamp", "open", "high", "low", "close", "volume"]
    assert len(loaded_csv) == 20
    assert isinstance(loaded_csv["timestamp"].dtype, pd.DatetimeTZDtype)
    assert str(loaded_csv["timestamp"].dtype.tz) == "UTC"

    # JSON wrapper with millisecond epoch timestamps
    json_rows = []
    for idx, r in enumerate(rows):
        ts_ms = int((BASE_TS + timedelta(minutes=idx)).timestamp() * 1000)
        json_rows.append(
            {
                "timestamp": ts_ms,
                "open": r["open"],
                "high": r["high"],
                "low": r["low"],
                "close": r["close"],
                "volume": r["volume"],
            }
        )
    json_path = tmp_path / "btcusdt_1m.json"
    json_path.write_text(json.dumps({"symbol": "BTCUSDT", "candles": json_rows}), encoding="utf-8")

    loaded_json = load_ohlcv_file(json_path)
    assert len(loaded_json) == 20
    assert loaded_json["timestamp"].iloc[0] == pd.Timestamp(BASE_TS)


def test_load_multi_asset_files_stitched_resampled_and_reported(tmp_path: Path) -> None:
    gold_rows = _generate_rows(900, base=2380.0, amp=1.8)
    part1 = tmp_path / "gold_p1.csv"
    part2 = tmp_path / "gold_p2.csv"
    pd.DataFrame(gold_rows[:455]).to_csv(part1, index=False)
    pd.DataFrame(gold_rows[450:]).to_csv(part2, index=False)

    btc_rows = _generate_rows(900, base=65000.0, amp=120.0)
    btc_json = tmp_path / "btc.json"
    btc_json.write_text(json.dumps(btc_rows), encoding="utf-8")

    gold_bundle = load_multi_asset_bundle_from_files(
        spec=AssetInstrumentSpec(symbol="XAUUSD", asset_class="GOLD", native_timeframe="1m"),
        file_paths=[part1, part2],
        resample_to="5m",
    )
    btc_bundle = load_multi_asset_bundle_from_files(
        spec=AssetInstrumentSpec(symbol="BTCUSDT", asset_class="CRYPTO", native_timeframe="1m"),
        file_paths=[btc_json],
        resample_to="5m",
    )

    assert gold_bundle.dropped_duplicate_rows == 5
    assert gold_bundle.row_count == 180
    assert gold_bundle.quality.passed is True
    assert btc_bundle.quality.passed is True

    report = build_multi_asset_report([gold_bundle, btc_bundle], generated_at=BASE_TS + timedelta(hours=15))
    assert report.total_assets == 2
    assert report.quality_passed_count == 2
    assert json.dumps(report.to_dict(), allow_nan=False)

    # CLI end-to-end check
    out_md = tmp_path / "comparison.md"
    rc = main(
        [
            "--asset",
            f"XAUUSD:GOLD:1m:{part1},{part2}",
            "--asset",
            f"BTCUSDT:CRYPTO:1m:{btc_json}",
            "--resample-to",
            "5m",
            "--output",
            str(out_md),
        ]
    )
    assert rc == 0
    assert out_md.exists()
    assert "# ATLAS Multi-Asset Regime & Volatility Comparison" in out_md.read_text(encoding="utf-8")


def test_history_loader_fails_closed_on_invalid_files_and_db_paths(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_ohlcv_file(tmp_path / "does_not_exist.csv")

    with pytest.raises(ValueError, match="database"):
        load_ohlcv_file(tmp_path / "atlas.db")

    txt_file = tmp_path / "bad.txt"
    txt_file.write_text("hello", encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported file extension"):
        load_ohlcv_file(txt_file)

    # Missing volume column
    bad_cols = tmp_path / "missing_vol.csv"
    pd.DataFrame(
        [{"timestamp": BASE_TS.isoformat(), "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.5}]
    ).to_csv(bad_cols, index=False)
    with pytest.raises(ValueError, match="missing required OHLCV columns"):
        load_ohlcv_file(bad_cols)

    # Out-of-order timestamps fail closed by default, succeed when sort_timestamps=True
    rows = _generate_rows(5, base=100.0, amp=1.0)
    unordered = [rows[1], rows[0], rows[2], rows[3], rows[4]]
    unordered_csv = tmp_path / "unordered.csv"
    pd.DataFrame(unordered).to_csv(unordered_csv, index=False)
    with pytest.raises(ValueError, match="not monotonic increasing"):
        load_ohlcv_file(unordered_csv, sort_timestamps=False)

    sorted_df = load_ohlcv_file(unordered_csv, sort_timestamps=True)
    assert sorted_df["timestamp"].is_monotonic_increasing

    # CLI refuses writing report into a .db file
    valid_csv = tmp_path / "valid.csv"
    pd.DataFrame(_generate_rows(120, base=100.0, amp=1.0)).to_csv(valid_csv, index=False)
    with pytest.raises(ValueError, match="database"):
        main(
            [
                "--asset",
                f"AAPL:STOCKS:1m:{valid_csv}",
                "--output",
                str(tmp_path / "atlas.db"),
            ]
        )