from __future__ import annotations

import ast
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

from app.analysis.multi_asset_history import AssetInstrumentSpec, build_multi_asset_bundle
from app.analysis.parameter_sensitivity import (
    ParameterSensitivityReport,
    main as cli_main,
    run_parameter_sensitivity,
)
from app.analysis.walk_forward import WalkForwardConfig

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASE_TS = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)


def _make_frame(count: int, base: float, amp: float) -> pd.DataFrame:
    rows = []
    price = base
    for i in range(count):
        step = math.sin(i * 0.17) * amp + (amp * 0.45 if i % 2 == 0 else -amp * 0.38)
        price = max(10.0, price + step)
        close = max(5.0, price + amp * 0.3 * math.cos(i * 0.23))
        rows.append(
            {
                "timestamp": BASE_TS + pd.Timedelta(minutes=i),
                "open": round(price, 6),
                "high": round(max(price, close) + amp * 1.4, 6),
                "low": round(max(1.0, min(price, close) - amp * 1.4), 6),
                "close": round(close, 6),
                "volume": round(140.0 + (i % 9) * 20.0, 2),
            }
        )
    return pd.DataFrame(rows)


def _bundle(symbol: str = "BTCUSDT", asset_class: str = "CRYPTO", count: int = 400) -> object:
    return build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol=symbol, asset_class=asset_class, native_timeframe="1m"),
        chunks=[_make_frame(count, base=50000.0 if asset_class == "CRYPTO" else 100.0, amp=80.0 if asset_class == "CRYPTO" else 0.5)],
    )


def test_parameter_sensitivity_ast_import_boundary() -> None:
    source = (PROJECT_ROOT / "app/analysis/parameter_sensitivity.py").read_text(encoding="utf-8")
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


def test_parameter_sensitivity_neighborhood_classification() -> None:
    wf = WalkForwardConfig(
        train_bars=60, test_bars=20, step_bars=20,
        minimum_train_trades=0, minimum_test_trades=0,
    )
    bundle = _bundle()
    report = run_parameter_sensitivity(
        bundle,  # type: ignore[arg-type]
        strategy_family="trend_breakout",
        walk_forward_config=wf,
        evaluation_time=BASE_TS + timedelta(minutes=401),
    )

    assert isinstance(report, ParameterSensitivityReport)
    assert report.neighbor_count == 3
    assert report.symbol == "BTCUSDT"
    assert report.strategy_family == "trend_breakout"
    assert report.stability_classification in {"ROBUST", "MODERATE", "FRAGILE"}
    assert 0.0 <= report.pass_ratio_pct <= 100.0
    assert len(report.points) == 3

    lookbacks = sorted(p.parameters["lookback"] for p in report.points)
    assert lookbacks == [9, 12, 15]  # 0.75x / 1.0x / 1.25x of 12
    for p in report.points:
        assert p.total_windows >= 1
        assert 0.0 <= p.oos_pass_rate_pct <= 100.0
        assert p.oos_sharpe is None or math.isfinite(p.oos_sharpe)

    md = report.format_markdown()
    assert "# ATLAS Parameter Sensitivity Analysis" in md
    assert "Advisory Notice:" in md


def test_parameter_sensitivity_strict_json() -> None:
    wf = WalkForwardConfig(
        train_bars=60, test_bars=20, step_bars=20,
        minimum_train_trades=0, minimum_test_trades=0,
    )
    report = run_parameter_sensitivity(
        _bundle(),
        strategy_family="mean_reversion",
        walk_forward_config=wf,
        evaluation_time=BASE_TS + timedelta(minutes=401),
    )
    parsed = json.loads(json.dumps(report.to_dict(), allow_nan=False))
    assert parsed["advisory_only"] is True
    assert parsed["summary"]["stability_classification"] in {"ROBUST", "MODERATE", "FRAGILE"}
    assert parsed["instrument"]["symbol"] == "BTCUSDT"


def test_parameter_sensitivity_fail_closed() -> None:
    wf = WalkForwardConfig(
        train_bars=60, test_bars=20, step_bars=20,
        minimum_train_trades=0, minimum_test_trades=0,
    )
    # Unknown strategy family.
    with pytest.raises(ValueError, match="strategy_family"):
        run_parameter_sensitivity(
            _bundle(),  # type: ignore[arg-type]
            strategy_family="does_not_exist",
            walk_forward_config=wf,
        )

    # Insufficient bars.
    tiny = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="BTCUSDT", asset_class="CRYPTO", native_timeframe="1m"),
        chunks=[_make_frame(80, base=50000.0, amp=80.0)],
    )
    with pytest.raises(ValueError, match="insufficient bars"):
        run_parameter_sensitivity(tiny, strategy_family="trend_breakout", walk_forward_config=wf)

    # Failed data quality gate.
    blocked = build_multi_asset_bundle(
        spec=AssetInstrumentSpec(symbol="BTCUSDT", asset_class="CRYPTO", native_timeframe="1m"),
        chunks=[_make_frame(20, base=50000.0, amp=80.0)],
    )
    if not blocked.quality.passed:
        with pytest.raises(ValueError, match="data quality"):
            run_parameter_sensitivity(blocked, strategy_family="trend_breakout", walk_forward_config=wf)


# ---------------------------------------------------------------------------
# CLI tests
# ---------------------------------------------------------------------------


def test_parameter_sensitivity_cli_end_to_end(tmp_path: Path, capsys) -> None:
    csv_path = tmp_path / "btc.csv"
    _make_frame(400, base=50000.0, amp=80.0).to_csv(csv_path, index=False)

    argv = [
        "--symbol", "BTCUSDT",
        "--asset-class", "CRYPTO",
        "--timeframe", "1m",
        "--files", str(csv_path),
        "--strategy-family", "trend_breakout",
        "--format", "markdown",
    ]
    assert cli_main(argv) == 0
    md = capsys.readouterr().out
    assert "# ATLAS Parameter Sensitivity Analysis" in md
    assert "BTCUSDT" in md

    out_json = tmp_path / "sensitivity.json"
    argv_json = [
        "--symbol", "BTCUSDT",
        "--asset-class", "CRYPTO",
        "--timeframe", "1m",
        "--files", str(csv_path),
        "--strategy-family", "trend_breakout",
        "--format", "json",
        "--output", str(out_json),
    ]
    assert cli_main(argv_json) == 0
    capsys.readouterr()
    parsed = json.loads(json.dumps(json.loads(out_json.read_text(encoding="utf-8")), allow_nan=False))
    assert parsed["advisory_only"] is True
    assert parsed["summary"]["neighbor_count"] == 3


def test_parameter_sensitivity_cli_fail_closed(tmp_path: Path, capsys) -> None:
    csv_path = tmp_path / "btc.csv"
    _make_frame(400, base=50000.0, amp=80.0).to_csv(csv_path, index=False)

    # Database-suffixed input refused.
    db_in = tmp_path / "btc.db"
    db_in.write_bytes(b"")
    with pytest.raises(ValueError, match="database"):
        cli_main([
            "--symbol", "BTCUSDT", "--asset-class", "CRYPTO", "--timeframe", "1m",
            "--files", str(db_in),
        ])
    assert capsys.readouterr().out == ""

    # Database-suffixed output refused.
    with pytest.raises(ValueError, match="database"):
        cli_main([
            "--symbol", "BTCUSDT", "--asset-class", "CRYPTO", "--timeframe", "1m",
            "--files", str(csv_path),
            "--format", "json",
            "--output", str(tmp_path / "out.sqlite"),
        ])

    # Insufficient bars refused.
    tiny_csv = tmp_path / "tiny.csv"
    _make_frame(90, base=50000.0, amp=80.0).to_csv(tiny_csv, index=False)
    with pytest.raises(ValueError, match="insufficient bars"):
        cli_main([
            "--symbol", "BTCUSDT", "--asset-class", "CRYPTO", "--timeframe", "1m",
            "--files", str(tiny_csv),
        ])


def test_parameter_sensitivity_cli_resample_and_sort(tmp_path: Path, capsys) -> None:
    """--resample-to / --sort-timestamps work end-to-end; still fail closed when
    resampled bars fall below the walk-forward minimum."""
    from app.analysis.resampler import resample_ohlcv

    csv_path = tmp_path / "btc_1m.csv"
    _make_frame(720, base=50000.0, amp=80.0).to_csv(csv_path, index=False)

    # Sanity: resampling 720 1m bars to 5m yields enough complete buckets
    # for train_bars=60 + test_bars=20 after warm-up.
    probe = resample_ohlcv(
        _make_frame(720, base=50000.0, amp=80.0),
        source_timeframe="1m",
        target_timeframe="5m",
        require_complete_buckets=True,
    )
    assert probe.frame.shape[0] >= 100

    argv = [
        "--symbol", "BTCUSDT",
        "--asset-class", "CRYPTO",
        "--timeframe", "1m",
        "--files", str(csv_path),
        "--resample-to", "5m",
        "--sort-timestamps",
        "--strategy-family", "trend_breakout",
        "--format", "markdown",
    ]
    assert cli_main(argv) == 0
    md = capsys.readouterr().out
    assert "# ATLAS Parameter Sensitivity Analysis" in md
    assert "5m" in md

    # Resampled data too short for the walk-forward minimum fails closed.
    short_csv = tmp_path / "short_1m.csv"
    _make_frame(240, base=50000.0, amp=80.0).to_csv(short_csv, index=False)
    with pytest.raises(ValueError):
        cli_main(
            [
                "--symbol", "BTCUSDT",
                "--asset-class", "CRYPTO",
                "--timeframe", "1m",
                "--files", str(short_csv),
                "--resample-to", "30m",
                "--sort-timestamps",
            ]
        )
