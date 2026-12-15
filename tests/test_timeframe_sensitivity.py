import hashlib
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

from app.analysis.timeframe_sensitivity import (
    format_timeframe_sensitivity_markdown,
    main,
    resample_candles,
    run_timeframe_sensitivity,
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


def _create_synthetic_db(path: Path, *, btc_candles: int = 300) -> Path:
    _create_candle_db(path)
    conn = sqlite3.connect(str(path))
    try:
        _insert_leg_pattern(conn, "BTCUSDT", step=0.5, half_range=0.5, candles=btc_candles)
        _insert_leg_pattern(conn, "ETHUSDT", step=3.0, half_range=2.0)
        conn.commit()
    finally:
        conn.close()
    return path


def _explicit_frame() -> pd.DataFrame:
    """10 one-minute candles with hand-computable OHLCV aggregates."""
    rows = []
    for i in range(10):
        open_ = 100.0 + i
        rows.append(
            {
                "timestamp": BASE_TIME + timedelta(minutes=i),
                "open": open_,
                "high": open_ + 2.0,
                "low": open_ - 1.0,
                "close": open_ + 1.0,
                "volume": float(i + 1),
            }
        )
    return pd.DataFrame(rows)


def _row(payload, symbol, timeframe):
    for row in payload["results"]:
        if row["symbol"] == symbol and row["timeframe"] == timeframe:
            return row
    raise AssertionError(f"no row for {symbol} @ {timeframe}")


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_resample_ohlcv_aggregation_accuracy():
    frame = _explicit_frame()

    five = resample_candles(frame, "5m")
    assert len(five) == 2

    first = five.iloc[0]
    assert first["timestamp"] == BASE_TIME
    assert first["open"] == pytest.approx(100.0)   # first
    assert first["high"] == pytest.approx(106.0)   # max(102..106)
    assert first["low"] == pytest.approx(99.0)     # min(99..103)
    assert first["close"] == pytest.approx(105.0)  # last
    assert first["volume"] == pytest.approx(15.0)  # 1+2+3+4+5

    second = five.iloc[1]
    assert second["timestamp"] == BASE_TIME + timedelta(minutes=5)
    assert second["open"] == pytest.approx(105.0)
    assert second["high"] == pytest.approx(111.0)  # max(107..111)
    assert second["low"] == pytest.approx(104.0)   # min(104..108)
    assert second["close"] == pytest.approx(110.0)
    assert second["volume"] == pytest.approx(40.0)  # 6+7+8+9+10

    # Pandas-style alias resolves identically.
    five_min = resample_candles(frame, "5min")
    assert len(five_min) == 2
    assert five_min.iloc[0]["close"] == pytest.approx(105.0)

    # 1m resampling is the identity (complete bars only).
    one = resample_candles(frame, "1m")
    assert len(one) == 10
    assert one.iloc[9]["close"] == pytest.approx(110.0)

    # 15m bucket would be incomplete (only 10 source candles) -> dropped.
    fifteen = resample_candles(frame, "15min")
    assert len(fifteen) == 0
    assert list(fifteen.columns) == ["timestamp", "open", "high", "low", "close", "volume"]


def test_resample_rejects_invalid_timeframe():
    frame = _explicit_frame()
    with pytest.raises(ValueError):
        resample_candles(frame, "7x")
    with pytest.raises(ValueError):
        resample_candles(frame, "0m")


def test_multi_timeframe_comparison_output(tmp_path):
    db_path = _create_synthetic_db(tmp_path / "multi.db")

    payload = run_timeframe_sensitivity(
        db_path=db_path,
        symbols=["BTCUSDT"],
        timeframes=["1m", "5m", "15m"],
    )

    one_m = _row(payload, "BTCUSDT", "1m")
    assert one_m["bars"] == 300
    assert one_m["trades"] > 0
    assert one_m["avg_atr"] == pytest.approx(1.5, abs=0.05)
    assert 0.0 <= one_m["win_rate"] <= 1.0
    assert one_m["total_fees"] > 0.0

    five_m = _row(payload, "BTCUSDT", "5m")
    assert five_m["bars"] == 60
    assert five_m["avg_atr"] is not None and five_m["avg_atr"] > 0.0

    # 15m: 20 bars, all consumed by indicator warm-up (sma_50) -> zero row
    # with the true bar count preserved.
    fifteen_m = _row(payload, "BTCUSDT", "15m")
    assert fifteen_m["bars"] == 20
    assert fifteen_m["trades"] == 0
    assert fifteen_m["net_pnl"] == 0.0
    assert fifteen_m["avg_atr"] is None

    for row in payload["results"]:
        assert set(row) >= {
            "symbol", "timeframe", "bars", "trades", "win_rate",
            "net_pnl", "total_fees", "gross_pnl", "max_drawdown", "avg_atr",
        }
        assert row["gross_pnl"] == pytest.approx(
            row["net_pnl"] + row["total_fees"], abs=1e-6
        )

    markdown = format_timeframe_sensitivity_markdown(payload)
    assert "Multi-Timeframe Sensitivity" in markdown
    assert "BTCUSDT" in markdown
    assert "Max drawdown" in markdown
    json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)


def test_missing_and_insufficient_candles_handling(tmp_path):
    db_path = _create_synthetic_db(tmp_path / "short.db", btc_candles=10)

    payload = run_timeframe_sensitivity(
        db_path=db_path,
        symbols=["BTCUSDT", "SOLUSDT"],
        timeframes=["1m", "5m", "15m"],
    )

    # Only 10 source candles: 1m bars=10 but nothing survives warm-up;
    # 5m yields 2 complete bars; 15m yields none.
    assert _row(payload, "BTCUSDT", "1m")["bars"] == 10
    assert _row(payload, "BTCUSDT", "1m")["trades"] == 0
    assert _row(payload, "BTCUSDT", "5m")["bars"] == 2
    assert _row(payload, "BTCUSDT", "5m")["trades"] == 0
    assert _row(payload, "BTCUSDT", "15m")["bars"] == 0

    # Absent symbol: zeroed rows with bars=0 for every timeframe.
    for timeframe in ("1m", "5m", "15m"):
        row = _row(payload, "SOLUSDT", timeframe)
        assert row["bars"] == 0
        assert row["trades"] == 0
        assert row["avg_atr"] is None


def test_strict_read_only_guarantee(tmp_path):
    db_path = _create_synthetic_db(tmp_path / "readonly.db")
    before_hash = _file_sha256(db_path)
    before_mtime_ns = db_path.stat().st_mtime_ns

    payload = run_timeframe_sensitivity(
        db_path=db_path,
        symbols=["BTCUSDT", "ETHUSDT"],
        timeframes=["1m", "5m"],
    )
    assert _row(payload, "BTCUSDT", "1m")["trades"] > 0

    assert _file_sha256(db_path) == before_hash
    assert db_path.stat().st_mtime_ns == before_mtime_ns
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db_path) + suffix).exists()


def test_missing_db_rejected(tmp_path):
    with pytest.raises(FileNotFoundError):
        run_timeframe_sensitivity(db_path=tmp_path / "missing.db")


def test_cli_main_markdown_and_json(tmp_path, capsys):
    db_path = _create_synthetic_db(tmp_path / "cli.db")

    assert (
        main(
            [
                "--db",
                str(db_path),
                "--symbols",
                "BTCUSDT,ETHUSDT",
                "--timeframes",
                "1m,5m,15m",
                "--fast",
                "9",
                "--slow",
                "21",
            ]
        )
        == 0
    )
    markdown = capsys.readouterr().out
    assert "Multi-Timeframe Sensitivity" in markdown
    assert "BTCUSDT" in markdown
    assert "ETHUSDT" in markdown
    assert "15m" in markdown

    assert (
        main(
            [
                "--db",
                str(db_path),
                "--symbols",
                "BTCUSDT",
                "--timeframes",
                "1m,5min",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["source_timeframe"] == "1m"
    assert _row(payload, "BTCUSDT", "1m")["bars"] == 300
    assert _row(payload, "BTCUSDT", "5m")["bars"] == 60


def test_cli_subprocess_module_entrypoint(tmp_path):
    db_path = _create_synthetic_db(tmp_path / "subprocess.db")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.analysis.timeframe_sensitivity",
            "--db",
            str(db_path),
            "--symbols",
            "BTCUSDT",
            "--timeframes",
            "1m,5m,15m",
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
    assert _row(payload, "BTCUSDT", "1m")["trades"] > 0
    assert _row(payload, "BTCUSDT", "15m")["bars"] == 20
    assert _row(payload, "BTCUSDT", "15m")["trades"] == 0
