from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path

import pandas as pd
import pytest

from app.analysis.experiment_store import ResearchExperimentStore
from app.analysis.multi_asset_history import AssetInstrumentSpec
from app.analysis.offline_quant_runner import main, run_offline_quant_from_files
from app.analysis.walk_forward import WalkForwardConfig

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASE_TS = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)


def _oscillating_rows(count: int, base: float, amp: float) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    price = base
    for i in range(count):
        step = math.sin(i * 0.17) * amp + (amp * 0.45 if i % 2 == 0 else -amp * 0.38)
        price = max(10.0, price + step)
        close = max(5.0, price + amp * 0.3 * math.cos(i * 0.23))
        high = max(price, close) + amp * 1.4
        low = max(1.0, min(price, close) - amp * 1.4)
        rows.append(
            {
                "timestamp": (BASE_TS + timedelta(minutes=i)).isoformat(),
                "open": round(price, 6),
                "high": round(high, 6),
                "low": round(low, 6),
                "close": round(close, 6),
                "volume": round(140.0 + (i % 9) * 20.0, 2),
            }
        )
    return rows


def test_offline_quant_runner_ast_import_boundary() -> None:
    source = (PROJECT_ROOT / "app/analysis/offline_quant_runner.py").read_text(encoding="utf-8")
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


def test_run_offline_quant_from_stitched_files_persists_html_json_and_store(tmp_path: Path) -> None:
    rows = _oscillating_rows(1200, base=2400.0, amp=1.5)
    part_csv = tmp_path / "xauusd_part1.csv"
    part_json = tmp_path / "xauusd_part2.json"
    pd.DataFrame(rows[:605]).to_csv(part_csv, index=False)
    part_json.write_text(json.dumps({"candles": rows[600:]}), encoding="utf-8")

    spec = AssetInstrumentSpec(
        symbol="XAUUSD",
        asset_class="GOLD",
        native_timeframe="1m",
        provider="local_file",
    )
    store_path = tmp_path / "research_experiments.db"
    html_path = tmp_path / "dashboard.html"
    json_path = tmp_path / "report.json"

    res = run_offline_quant_from_files(
        spec=spec,
        file_paths=[part_csv, part_json],
        resample_to="5m",
        walk_forward_config=WalkForwardConfig(
            train_bars=30,
            test_bars=10,
            step_bars=10,
            minimum_train_trades=0,
            minimum_test_trades=0,
        ),
        mc_simulations=50,
        mc_seed=42,
        evaluation_time=BASE_TS + timedelta(minutes=1201),
        store_db_path=store_path,
        html_output_path=html_path,
        json_output_path=json_path,
    )

    assert res.bundle.dropped_duplicate_rows == 5
    assert res.bundle.row_count == 240
    assert res.bundle.timeframe == "5m"
    assert res.report.tournament.batch_result is not None
    assert res.report.tournament.batch_result.total_candidates == 6
    assert res.experiment_run_id is not None
    assert html_path.exists()
    assert "ATLAS Quant Research Lab" in html_path.read_text(encoding="utf-8")
    assert json_path.exists()
    parsed_json = json.loads(json_path.read_text(encoding="utf-8"))
    assert parsed_json["instrument"]["symbol"] == "XAUUSD"
    assert parsed_json["instrument"]["asset_class"] == "GOLD"

    store = ResearchExperimentStore(store_path)
    assert len(store.recent_runs(symbol="XAUUSD")) == 1


def test_offline_quant_runner_fails_closed_on_atlas_db_naive_time_and_short_data(tmp_path: Path) -> None:
    rows = _oscillating_rows(1200, base=100.0, amp=0.5)
    csv_path = tmp_path / "btc.csv"
    pd.DataFrame(rows).to_csv(csv_path, index=False)
    spec = AssetInstrumentSpec(symbol="BTCUSDT", asset_class="CRYPTO", native_timeframe="1m")

    with pytest.raises(ValueError, match="atlas.db"):
        run_offline_quant_from_files(
            spec=spec,
            file_paths=[csv_path],
            store_db_path=tmp_path / "atlas.db",
            evaluation_time=BASE_TS + timedelta(minutes=1201),
        )

    with pytest.raises(ValueError, match="database"):
        run_offline_quant_from_files(
            spec=spec,
            file_paths=[csv_path],
            html_output_path=tmp_path / "forbidden.db",
            evaluation_time=BASE_TS + timedelta(minutes=1201),
        )

    with pytest.raises(ValueError, match="timezone-aware"):
        run_offline_quant_from_files(
            spec=spec,
            file_paths=[csv_path],
            evaluation_time=datetime(2026, 10, 2, 0, 0),
        )

    short_csv = tmp_path / "short.csv"
    pd.DataFrame(rows[:25]).to_csv(short_csv, index=False)
    with pytest.raises(ValueError, match="data quality check failed"):
        run_offline_quant_from_files(
            spec=spec,
            file_paths=[short_csv],
            evaluation_time=BASE_TS + timedelta(minutes=30),
        )


def test_offline_quant_runner_cli_end_to_end(tmp_path: Path, capsys) -> None:
    rows = _oscillating_rows(450, base=50000.0, amp=80.0)
    csv_path = tmp_path / "btcusdt_1m.csv"
    pd.DataFrame(rows).to_csv(csv_path, index=False)
    html_out = tmp_path / "cli_dash.html"

    rc = main(
        [
            "--symbol",
            "BTCUSDT",
            "--asset-class",
            "CRYPTO",
            "--timeframe",
            "1m",
            "--files",
            str(csv_path),
            "--mc-simulations",
            "40",
            "--mc-seed",
            "7",
            "--html-out",
            str(html_out),
        ]
    )
    assert rc == 0
    assert html_out.exists()
    out_payload = json.loads(capsys.readouterr().out)
    assert out_payload["symbol"] == "BTCUSDT"
    assert out_payload["asset_class"] == "CRYPTO"