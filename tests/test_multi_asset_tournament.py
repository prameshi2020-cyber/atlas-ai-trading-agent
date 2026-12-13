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
    build_multi_asset_bundle,
)
from app.analysis.multi_asset_tournament import (
    MultiAssetTournamentReport,
    run_multi_asset_tournament,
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
        high = max(price, close) + amp * 1.4
        low = max(1.0, min(price, close) - amp * 1.4)
        rows.append(
            {
                "timestamp": BASE_TS + timedelta(minutes=i),
                "open": round(price, 6),
                "high": round(high, 6),
                "low": round(low, 6),
                "close": round(close, 6),
                "volume": round(140.0 + (i % 9) * 20.0, 2),
            }
        )
    return pd.DataFrame(rows)


def _bundle(
    symbol: str,
    asset_class: str,
    count: int = 400,
    base: float = 100.0,
    amp: float = 0.5,
):
    return build_multi_asset_bundle(
        spec=AssetInstrumentSpec(
            symbol=symbol, asset_class=asset_class, native_timeframe="1m"
        ),
        chunks=[_make_frame(count, base=base, amp=amp)],
    )


def test_multi_asset_tournament_ast_import_boundary() -> None:
    source = (PROJECT_ROOT / "app/analysis/multi_asset_tournament.py").read_text(
        encoding="utf-8"
    )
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
                assert not alias.name.startswith(forbidden), (
                    f"forbidden import {alias.name}"
                )
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(forbidden), (
                f"forbidden import from {node.module}"
            )


def test_multi_asset_tournament_across_four_asset_classes(tmp_path: Path) -> None:
    wf = WalkForwardConfig(
        train_bars=60,
        test_bars=20,
        step_bars=20,
        minimum_train_trades=0,
        minimum_test_trades=0,
    )
    bundles = [
        _bundle("BTCUSDT", "CRYPTO", base=50000.0, amp=80.0),
        _bundle("XAUUSD", "GOLD", base=2400.0, amp=1.5),
        _bundle("EURUSD", "FX", base=1.10, amp=0.0006),
        _bundle("AAPL", "STOCKS", base=230.0, amp=0.9),
    ]

    report = run_multi_asset_tournament(
        bundles,
        walk_forward_config=wf,
        mc_simulations=15,
        mc_seed=42,
        evaluation_time=BASE_TS + timedelta(minutes=401),
    )

    assert isinstance(report, MultiAssetTournamentReport)
    assert report.total_assets == 4
    assert {s.symbol for s in report.summaries} == {
        "BTCUSDT",
        "XAUUSD",
        "EURUSD",
        "AAPL",
    }
    assert {s.asset_class for s in report.summaries} == {
        "CRYPTO",
        "GOLD",
        "FX",
        "STOCKS",
    }
    for s in report.summaries:
        assert s.quality_passed is True
        assert s.total_candidates == 6
        assert s.best_oos_return_pct is None or math.isfinite(s.best_oos_return_pct)
        assert (
            s.mc_ruin_probability_pct is None
            or 0.0 <= s.mc_ruin_probability_pct <= 100.0
        )

    md = report.format_markdown()
    assert "# ATLAS Multi-Asset Strategy Tournament" in md
    assert "BTCUSDT" in md
    assert "Advisory Notice:" in md

    parsed = json.loads(json.dumps(report.to_dict(), allow_nan=False))
    assert parsed["advisory_only"] is True
    assert parsed["summary"]["total_assets"] == 4
    assert len(parsed["summaries"]) == 4


def test_multi_asset_tournament_fails_closed_on_bad_inputs(tmp_path: Path) -> None:
    btc = _bundle("BTCUSDT", "CRYPTO")

    with pytest.raises(ValueError, match="empty"):
        run_multi_asset_tournament([])

    with pytest.raises(ValueError, match="duplicate symbol"):
        run_multi_asset_tournament([btc, btc])

    with pytest.raises(ValueError, match="timezone-aware"):
        run_multi_asset_tournament(
            [btc],
            evaluation_time=datetime(2026, 10, 2, 0, 0),
        )


# ---------------------------------------------------------------------------
# CLI tests
# ---------------------------------------------------------------------------


def test_multi_asset_tournament_cli_end_to_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from app.analysis.multi_asset_tournament import main as cli_main

    csv_btc = tmp_path / "btc.csv"
    _make_frame(400, base=50000.0, amp=80.0).to_csv(csv_btc, index=False)
    csv_xau = tmp_path / "xau.csv"
    _make_frame(400, base=2400.0, amp=1.5).to_csv(csv_xau, index=False)

    base_argv = [
        "--asset",
        f"BTCUSDT:CRYPTO:1m:{csv_btc}",
        "--asset",
        f"XAUUSD:GOLD:1m:{csv_xau}",
        "--mc-simulations",
        "15",
        "--mc-seed",
        "42",
    ]

    assert cli_main(base_argv + ["--format", "markdown"]) == 0
    md = capsys.readouterr().out
    assert "# ATLAS Multi-Asset Strategy Tournament" in md
    assert "BTCUSDT" in md and "XAUUSD" in md

    out_json = tmp_path / "tournament.json"
    assert cli_main(base_argv + ["--format", "json", "--output", str(out_json)]) == 0
    capsys.readouterr()

    parsed = json.loads(
        json.dumps(json.loads(out_json.read_text(encoding="utf-8")), allow_nan=False)
    )
    assert parsed["advisory_only"] is True
    assert parsed["summary"]["total_assets"] == 2
    symbols = {s["symbol"] for s in parsed["summaries"]}
    assert symbols == {"BTCUSDT", "XAUUSD"}


def test_multi_asset_tournament_cli_fail_closed_on_dup_naive_and_db_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from app.analysis.multi_asset_tournament import main as cli_main

    csv_btc = tmp_path / "btc.csv"
    _make_frame(400, base=50000.0, amp=80.0).to_csv(csv_btc, index=False)
    csv_btc2 = tmp_path / "btc2.csv"
    _make_frame(400, base=51000.0, amp=80.0).to_csv(csv_btc2, index=False)

    # Duplicate symbols via two --asset specs with the same symbol.
    with pytest.raises(ValueError, match="duplicate symbol"):
        cli_main(
            [
                "--asset",
                f"BTCUSDT:CRYPTO:1m:{csv_btc}",
                "--asset",
                f"BTCUSDT:CRYPTO:1m:{csv_btc2}",
            ]
        )
    assert capsys.readouterr().out == ""

    # Database output paths are refused.
    db_out = tmp_path / "atlas.db"
    with pytest.raises(ValueError, match="database"):
        cli_main(
            [
                "--asset",
                f"BTCUSDT:CRYPTO:1m:{csv_btc}",
                "--format",
                "json",
                "--output",
                str(db_out),
            ]
        )
    assert not db_out.exists()
