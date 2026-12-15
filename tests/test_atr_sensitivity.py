import hashlib
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.analysis.atr_sensitivity import (
    build_atr_sensitivity_table,
    format_atr_sensitivity_markdown,
    main,
    run_atr_sensitivity,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASE_TIME = datetime(2026, 12, 15, tzinfo=timezone.utc)


def _create_candle_db(path: Path) -> Path:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS market_candles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume REAL NOT NULL,
                timestamp TEXT NOT NULL,
                UNIQUE(symbol, timeframe, timestamp)
            )
            """
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _insert_leg_pattern(conn, symbol, *, step, half_range, candles=300, leg=30):
    """Deterministic up/down leg candles starting at 100.0.

    True range per candle is ``step + 2 * half_range`` (e.g. BTC chop:
    step 0.5, half-range 0.5 -> ATR ~1.5 price units; ETH: step 3.0,
    half-range 2.0 -> ATR ~7.0 price units), so absolute price-unit
    minimum_atr thresholds gate the two symbols differently.
    """
    price = 100.0
    for i in range(candles):
        direction = step if (i // leg) % 2 == 0 else -step
        open_ = price
        close = price + direction
        conn.execute(
            """
            INSERT INTO market_candles (
                symbol, timeframe, open, high, low, close, volume, timestamp
            ) VALUES (?, '1m', ?, ?, ?, ?, 10.0, ?)
            """,
            (
                symbol,
                open_,
                max(open_, close) + half_range,
                min(open_, close) - half_range,
                close,
                (BASE_TIME + timedelta(minutes=i)).isoformat(),
            ),
        )
        price = close


def _create_synthetic_db(path: Path) -> Path:
    _create_candle_db(path)
    conn = sqlite3.connect(str(path))
    try:
        _insert_leg_pattern(conn, "BTCUSDT", step=0.5, half_range=0.5)
        _insert_leg_pattern(conn, "ETHUSDT", step=3.0, half_range=2.0)
        conn.commit()
    finally:
        conn.close()
    return path


def _row(payload, symbol, threshold):
    for row in payload["results"]:
        if row["symbol"] == symbol and row["minimum_atr"] == pytest.approx(threshold):
            return row
    raise AssertionError(f"no row for {symbol} @ {threshold}")


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_higher_minimum_atr_reduces_trades_in_low_volatility_chop(tmp_path):
    db_path = _create_synthetic_db(tmp_path / "chop.db")

    payload = run_atr_sensitivity(
        db_path=db_path,
        symbols=["BTCUSDT"],
        minimum_atr_thresholds=[0.0, 5.0, 10.0, 20.0],
    )

    baseline = _row(payload, "BTCUSDT", 0.0)
    assert baseline["trades"] > 0
    assert baseline["avg_atr"] == pytest.approx(1.5, abs=0.05)
    assert baseline["avg_atr"] < 5.0
    assert 0.0 <= baseline["win_rate"] <= 1.0
    assert baseline["total_fees"] > 0.0
    assert baseline["gross_pnl"] == pytest.approx(
        baseline["net_pnl"] + baseline["total_fees"], abs=1e-6
    )

    for threshold in (5.0, 10.0, 20.0):
        gated = _row(payload, "BTCUSDT", threshold)
        assert gated["trades"] == 0
        assert gated["trades"] < baseline["trades"]
        assert gated["net_pnl"] == 0.0
        assert gated["avg_atr"] == pytest.approx(baseline["avg_atr"])

    assert payload["minimum_atr_unit"].startswith("price units")
    assert payload["fast_period"] == 9
    assert payload["slow_period"] == 21
    assert payload["atr_period"] == 14
    assert payload["fee_rate"] == pytest.approx(0.001)
    assert payload["maximum_position_pct"] == pytest.approx(0.30)


def test_threshold_comparison_per_symbol_price_units(tmp_path):
    db_path = _create_synthetic_db(tmp_path / "multi.db")

    rows = build_atr_sensitivity_table(
        db_path=db_path,
        symbols=["BTCUSDT", "ETHUSDT"],
        minimum_atr_thresholds=[0.0, 5.0, 10.0],
    )
    assert len(rows) == 6

    btc_by_threshold = {
        row["minimum_atr"]: row for row in rows if row["symbol"] == "BTCUSDT"
    }
    eth_by_threshold = {
        row["minimum_atr"]: row for row in rows if row["symbol"] == "ETHUSDT"
    }

    # ETH ATR (~7.0 price units) clears a 5.0 gate but not a 10.0 gate,
    # proving thresholds are absolute price units, not relative bps.
    assert eth_by_threshold[5.0]["trades"] > 0
    assert eth_by_threshold[5.0]["trades"] == eth_by_threshold[0.0]["trades"]
    assert eth_by_threshold[10.0]["trades"] == 0
    assert btc_by_threshold[5.0]["trades"] == 0

    for row in rows:
        assert set(row) >= {
            "symbol",
            "minimum_atr",
            "trades",
            "win_rate",
            "net_pnl",
            "total_fees",
            "gross_pnl",
            "max_drawdown",
            "avg_atr",
        }
        assert row["gross_pnl"] == pytest.approx(
            row["net_pnl"] + row["total_fees"], abs=1e-6
        )


def test_table_markdown_contains_comparison(tmp_path):
    db_path = _create_synthetic_db(tmp_path / "table.db")
    payload = run_atr_sensitivity(
        db_path=db_path,
        symbols=["BTCUSDT"],
        minimum_atr_thresholds=[0.0, 5.0],
    )

    markdown = format_atr_sensitivity_markdown(payload)

    assert "ATR Threshold Sensitivity" in markdown
    assert "BTCUSDT" in markdown
    assert "minimum_atr" in markdown
    assert "Win rate" in markdown
    assert "Max drawdown" in markdown
    assert "Avg ATR" in markdown
    # JSON payload is strict-JSON serializable (no NaN/Inf leakage).
    json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)


def test_strict_read_only_behavior(tmp_path):
    db_path = _create_synthetic_db(tmp_path / "readonly.db")
    before_hash = _file_sha256(db_path)
    before_mtime_ns = db_path.stat().st_mtime_ns

    payload = run_atr_sensitivity(
        db_path=db_path,
        symbols=["BTCUSDT", "ETHUSDT"],
        minimum_atr_thresholds=[0.0, 20.0],
    )
    assert _row(payload, "BTCUSDT", 0.0)["trades"] > 0

    assert _file_sha256(db_path) == before_hash
    assert db_path.stat().st_mtime_ns == before_mtime_ns
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db_path) + suffix).exists()


def test_absent_symbol_yields_zero_rows(tmp_path):
    db_path = _create_synthetic_db(tmp_path / "absent.db")

    payload = run_atr_sensitivity(
        db_path=db_path,
        symbols=["SOLUSDT"],
        minimum_atr_thresholds=[0.0, 5.0],
    )

    assert len(payload["results"]) == 2
    for row in payload["results"]:
        assert row["trades"] == 0
        assert row["net_pnl"] == 0.0
        assert row["avg_atr"] is None


def test_missing_db_and_invalid_threshold_rejected(tmp_path):
    with pytest.raises(FileNotFoundError):
        run_atr_sensitivity(db_path=tmp_path / "missing.db")

    db_path = _create_synthetic_db(tmp_path / "invalid.db")
    with pytest.raises(ValueError):
        run_atr_sensitivity(
            db_path=db_path, minimum_atr_thresholds=[-1.0]
        )


def test_cli_main_markdown_and_json(tmp_path, capsys):
    db_path = _create_synthetic_db(tmp_path / "cli.db")

    assert (
        main(
            [
                "--db",
                str(db_path),
                "--symbols",
                "BTCUSDT,ETHUSDT",
                "--fast",
                "9",
                "--slow",
                "21",
            ]
        )
        == 0
    )
    markdown = capsys.readouterr().out
    assert "ATR Threshold Sensitivity" in markdown
    assert "BTCUSDT" in markdown
    assert "ETHUSDT" in markdown

    assert (
        main(
            [
                "--db",
                str(db_path),
                "--symbols",
                "BTCUSDT",
                "--thresholds",
                "0,20",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["timeframe"] == "1m"
    assert _row(payload, "BTCUSDT", 0.0)["trades"] > 0
    assert _row(payload, "BTCUSDT", 20.0)["trades"] == 0


def test_cli_subprocess_module_entrypoint(tmp_path):
    db_path = _create_synthetic_db(tmp_path / "subprocess.db")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.analysis.atr_sensitivity",
            "--db",
            str(db_path),
            "--symbols",
            "BTCUSDT,ETHUSDT",
            "--fast",
            "9",
            "--slow",
            "21",
            "--json",
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert _row(payload, "BTCUSDT", 0.0)["trades"] > 0
    assert _row(payload, "ETHUSDT", 20.0)["trades"] == 0
