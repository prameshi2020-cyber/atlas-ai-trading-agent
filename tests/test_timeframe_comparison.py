import hashlib
import json
import math
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.analysis.timeframe_comparison import (
    _json_safe,
    build_timeframe_comparison_from_db,
    main,
)
from app.config.settings import settings as app_settings

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASE = datetime(2026, 12, 15, tzinfo=timezone.utc)
BOUNDARY = "2026-12-15T17:40:00+00:00"

PHASE_KEYS = {
    "trades",
    "wins",
    "losses",
    "win_rate",
    "net_pnl",
    "total_fees",
    "gross_pnl",
    "avg_pnl",
    "avg_fee",
    "avg_hold_seconds",
    "stop_loss_count",
    "reversal_count",
    "friction_share_of_gross_abs",
}

EXPECTED_TOP_LEVEL_KEYS = {
    "db_path",
    "phase_boundary_time",
    "timeframes",
    "initial_equity",
    "atr_period",
    "paper_fee_rate",
    "paper_slippage_bps",
    "configured_round_trip_cost_pct",
    "phase_comparison",
    "timeframe_volatility_profile",
    "symbol_side_matrix",
    "executive_takeaways",
}


def _zero_bucket():
    return {
        "trades": 0,
        "wins": 0,
        "losses": 0,
        "win_rate": 0.0,
        "net_pnl": 0.0,
        "total_fees": 0.0,
        "gross_pnl": 0.0,
        "avg_pnl": 0.0,
        "avg_fee": 0.0,
        "avg_hold_seconds": None,
        "stop_loss_count": 0,
        "reversal_count": 0,
        "friction_share_of_gross_abs": None,
    }


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS trade_journal (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id TEXT,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            quantity REAL NOT NULL,
            entry_price REAL NOT NULL,
            exit_price REAL NOT NULL,
            entry_time TEXT NOT NULL,
            exit_time TEXT NOT NULL,
            pnl REAL NOT NULL,
            fee REAL NOT NULL,
            status TEXT NOT NULL,
            exit_reason TEXT
        );
        CREATE TABLE IF NOT EXISTS market_candles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume REAL NOT NULL,
            timestamp TEXT NOT NULL
        );
        """
    )


def _insert_trade(conn, trade_id, symbol, side, entry_time, exit_time, pnl, fee,
                  exit_reason, status="CLOSED"):
    conn.execute(
        """
        INSERT INTO trade_journal (
            trade_id, symbol, side, quantity, entry_price, exit_price,
            entry_time, exit_time, pnl, fee, status, exit_reason
        ) VALUES (?, ?, ?, 10.0, 100.0, 100.0, ?, ?, ?, ?, ?, ?)
        """,
        (trade_id, symbol, side, entry_time, exit_time, pnl, fee, status, exit_reason),
    )


def _insert_flat_candles(conn, symbol, timeframe, *, price, half_range, count, step):
    for i in range(count):
        ts = BASE + i * step
        conn.execute(
            """
            INSERT INTO market_candles (
                symbol, timeframe, open, high, low, close, volume, timestamp
            ) VALUES (?, ?, ?, ?, ?, ?, 10.0, ?)
            """,
            (symbol, timeframe, price, price + half_range, price - half_range,
             price, ts.isoformat()),
        )


def _create_populated_db(path: Path) -> Path:
    conn = sqlite3.connect(str(path))
    try:
        _create_schema(conn)

        # Flat candles: TR is constant (= 2 * half_range) on every bar,
        # so avg ATR and avg ATR % are exactly known. BTC has exact
        # rows at 1m/5m/15m; ETH has only 1m (5m/15m come from the
        # resample fallback); SOL has only 5m.
        _insert_flat_candles(conn, "BTCUSDT", "1m", price=100.0, half_range=1.0,
                             count=300, step=timedelta(minutes=1))
        _insert_flat_candles(conn, "BTCUSDT", "5m", price=100.0, half_range=2.0,
                             count=60, step=timedelta(minutes=5))
        _insert_flat_candles(conn, "BTCUSDT", "15m", price=100.0, half_range=3.0,
                             count=20, step=timedelta(minutes=15))
        _insert_flat_candles(conn, "ETHUSDT", "1m", price=200.0, half_range=5.0,
                             count=120, step=timedelta(minutes=1))
        _insert_flat_candles(conn, "SOLUSDT", "5m", price=50.0, half_range=1.0,
                             count=30, step=timedelta(minutes=5))

        # Pre-boundary (exit < 17:40Z)
        _insert_trade(conn, "p1", "BTCUSDT", "LONG",
                      "2026-12-15T14:00:00+00:00", "2026-12-15T15:00:00+00:00",
                      50.0, 1.0, "take_profit")
        _insert_trade(conn, "p2", "BTCUSDT", "LONG",
                      "2026-12-15T16:00:00+00:00", "2026-12-15T16:30:00+00:00",
                      -20.0, 1.0, "stop loss")
        _insert_trade(conn, "p3", "ETHUSDT", "SHORT",
                      "2026-12-15T15:00:00+00:00", "2026-12-15T15:10:00+00:00",
                      10.0, 0.5, "strategy reversal")
        # Post-boundary (exit >= 17:40Z; q1 exits exactly at the boundary)
        _insert_trade(conn, "q1", "BTCUSDT", "LONG",
                      "2026-12-15T17:00:00+00:00", "2026-12-15T17:40:00+00:00",
                      30.0, 1.0, "take_profit")
        _insert_trade(conn, "q2", "BTCUSDT", "SHORT",
                      "2026-12-15T18:00:00+00:00", "2026-12-15T18:20:00+00:00",
                      -40.0, 1.0, "stop loss")
        _insert_trade(conn, "q3", "ETHUSDT", "LONG",
                      "2026-12-15T19:00:00+00:00", "2026-12-15T19:30:00+00:00",
                      20.0, 0.5, "take_profit")
        _insert_trade(conn, "q4", "ETHUSDT", "LONG",
                      "2026-12-15T20:00:00+00:00", "2026-12-15T20:00:00+00:00",
                      -10.0, 0.5, "stop_loss")
        # Excluded: non-CLOSED row never enters any bucket.
        _insert_trade(conn, "open1", "BTCUSDT", "LONG",
                      "2026-12-15T21:00:00+00:00", "2026-12-15T21:10:00+00:00",
                      999.0, 9.9, "take_profit", status="OPEN")
        conn.commit()
    finally:
        conn.close()
    return path


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- phase comparison --------------------------------------------------------


def test_phase_split_counts_holds_and_reasons(tmp_path):
    db_path = _create_populated_db(tmp_path / "phases.db")

    payload = build_timeframe_comparison_from_db(db_path)
    phase = payload["phase_comparison"]

    pre = phase["pre_boundary"]
    assert set(pre) == PHASE_KEYS
    assert pre["trades"] == 3
    assert pre["wins"] == 2
    assert pre["losses"] == 1
    assert pre["win_rate"] == pytest.approx(2 / 3)
    assert pre["net_pnl"] == pytest.approx(40.0)
    assert pre["total_fees"] == pytest.approx(2.5)
    assert pre["gross_pnl"] == pytest.approx(42.5)
    assert pre["avg_pnl"] == pytest.approx(40.0 / 3)
    assert pre["avg_fee"] == pytest.approx(2.5 / 3)
    assert pre["avg_hold_seconds"] == pytest.approx(2000.0)  # (3600+1800+600)/3
    assert pre["stop_loss_count"] == 1
    assert pre["reversal_count"] == 1
    # fees / sum(|pnl+fee|) = 2.5 / (51 + 19 + 10.5)
    assert pre["friction_share_of_gross_abs"] == pytest.approx(2.5 / 80.5)

    post = phase["post_boundary"]
    assert post["trades"] == 4  # includes q1 exactly at the boundary
    assert post["wins"] == 2
    assert post["losses"] == 2
    assert post["win_rate"] == pytest.approx(0.5)
    assert post["net_pnl"] == pytest.approx(0.0)  # 30 -40 +20 -10
    assert post["total_fees"] == pytest.approx(3.0)
    assert post["gross_pnl"] == pytest.approx(3.0)
    assert post["avg_hold_seconds"] == pytest.approx(1350.0)  # (2400+1200+1800+0)/4
    assert post["stop_loss_count"] == 2  # "stop loss" and "stop_loss" variants
    assert post["reversal_count"] == 0
    assert post["friction_share_of_gross_abs"] == pytest.approx(3.0 / 100.0)

    overall = phase["overall"]
    assert overall["trades"] == 7  # OPEN row excluded
    assert overall["wins"] == 4
    assert overall["losses"] == 3
    assert overall["net_pnl"] == pytest.approx(40.0)  # pre 40 + post 0
    assert overall["total_fees"] == pytest.approx(5.5)
    assert overall["gross_pnl"] == pytest.approx(45.5)
    assert overall["avg_pnl"] == pytest.approx(40.0 / 7)
    assert overall["avg_hold_seconds"] == pytest.approx(11400.0 / 7)
    assert overall["stop_loss_count"] == 3
    assert overall["reversal_count"] == 1
    assert overall["friction_share_of_gross_abs"] == pytest.approx(5.5 / 180.5)

    json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)


@pytest.mark.parametrize(
    "boundary",
    [
        "2026-12-15T17:40:00+00:00",
        "2026-12-15T17:40:00Z",
        "2026-12-15T17:40:00",  # naive -> UTC
        "2026-12-15T19:40:00+02:00",  # same instant, other offset
    ],
)
def test_boundary_normalization_z_naive_and_offset(tmp_path, boundary):
    db_path = _create_populated_db(tmp_path / "boundary.db")

    payload = build_timeframe_comparison_from_db(
        db_path, phase_boundary_time=boundary
    )

    assert payload["phase_comparison"]["pre_boundary"]["trades"] == 3
    assert payload["phase_comparison"]["post_boundary"]["trades"] == 4
    assert payload["phase_boundary_time"] == boundary


def test_unparseable_exit_time_counts_in_overall_only(tmp_path):
    db_path = tmp_path / "bad_exit.db"
    conn = sqlite3.connect(str(db_path))
    try:
        _create_schema(conn)
        _insert_trade(conn, "ok", "BTCUSDT", "LONG",
                      "2026-12-15T10:00:00+00:00", "2026-12-15T11:00:00+00:00",
                      5.0, 0.5, "take_profit")
        _insert_trade(conn, "bad", "BTCUSDT", "LONG",
                      "2026-12-15T10:00:00+00:00", "not-a-time",
                      -5.0, 0.5, "stop loss")
        conn.commit()
    finally:
        conn.close()

    payload = build_timeframe_comparison_from_db(db_path)
    phase = payload["phase_comparison"]
    assert phase["overall"]["trades"] == 2
    assert phase["pre_boundary"]["trades"] == 1
    assert phase["post_boundary"]["trades"] == 0
    # Hold average only over the parseable pair.
    assert phase["overall"]["avg_hold_seconds"] == pytest.approx(3600.0)
    assert phase["overall"]["stop_loss_count"] == 1


# --- volatility profile --------------------------------------------------------


def test_timeframe_volatility_and_cost_coverage(tmp_path):
    db_path = _create_populated_db(tmp_path / "volatility.db")

    payload = build_timeframe_comparison_from_db(db_path)

    # Configured cost derives from the live paper fee/slippage settings.
    expected_cost = (
        app_settings.paper_fee_rate * 2 * 100
        + app_settings.paper_slippage_bps * 2 / 100
    )
    assert payload["configured_round_trip_cost_pct"] == pytest.approx(expected_cost)
    assert payload["paper_fee_rate"] == pytest.approx(app_settings.paper_fee_rate)
    assert payload["paper_slippage_bps"] == pytest.approx(
        app_settings.paper_slippage_bps
    )

    profile = payload["timeframe_volatility_profile"]
    assert set(profile) == {"BTCUSDT", "ETHUSDT", "SOLUSDT"}

    btc_1m = profile["BTCUSDT"]["1m"]
    assert btc_1m["bars"] == 300
    assert btc_1m["avg_atr"] == pytest.approx(2.0)
    assert btc_1m["avg_atr_pct"] == pytest.approx(2.0)
    assert btc_1m["atr_to_cost_ratio"] == pytest.approx(2.0 / expected_cost)
    assert btc_1m["estimated_bars_to_cover_cost"] == pytest.approx(expected_cost / 2.0)

    btc_5m = profile["BTCUSDT"]["5m"]
    assert btc_5m["bars"] == 60
    assert btc_5m["avg_atr"] == pytest.approx(4.0)
    assert btc_5m["avg_atr_pct"] == pytest.approx(4.0)
    assert btc_5m["estimated_bars_to_cover_cost"] == pytest.approx(expected_cost / 4.0)

    btc_15m = profile["BTCUSDT"]["15m"]
    assert btc_15m["bars"] == 20
    assert btc_15m["avg_atr"] == pytest.approx(6.0)
    assert btc_15m["avg_atr_pct"] == pytest.approx(6.0)

    # ETH has exact 1m rows only: 5m/15m come from complete-bucket
    # resampling (120 bars -> 24 / 8), preserving flat TR=10 at price 200.
    eth_1m = profile["ETHUSDT"]["1m"]
    assert eth_1m["bars"] == 120
    assert eth_1m["avg_atr"] == pytest.approx(10.0)
    assert eth_1m["avg_atr_pct"] == pytest.approx(5.0)
    assert profile["ETHUSDT"]["5m"]["bars"] == 24
    assert profile["ETHUSDT"]["5m"]["avg_atr"] == pytest.approx(10.0)
    assert profile["ETHUSDT"]["15m"]["bars"] == 8

    # SOL only has exact 5m rows; other timeframes are zeroed entries.
    sol_5m = profile["SOLUSDT"]["5m"]
    assert sol_5m["bars"] == 30
    assert sol_5m["avg_atr_pct"] == pytest.approx(4.0)  # TR 2 at price 50
    sol_1m = profile["SOLUSDT"]["1m"]
    assert sol_1m["bars"] == 0
    assert sol_1m["avg_atr"] is None
    assert sol_1m["avg_atr_pct"] is None
    assert sol_1m["atr_to_cost_ratio"] is None
    assert sol_1m["estimated_bars_to_cover_cost"] is None
    assert sol_1m["configured_round_trip_cost_pct"] == pytest.approx(expected_cost)


def test_volatility_insufficient_bars_for_atr_period(tmp_path):
    db_path = tmp_path / "short_series.db"
    conn = sqlite3.connect(str(db_path))
    try:
        _create_schema(conn)
        _insert_flat_candles(conn, "BTCUSDT", "1m", price=100.0, half_range=1.0,
                             count=10, step=timedelta(minutes=1))
        conn.commit()
    finally:
        conn.close()

    payload = build_timeframe_comparison_from_db(db_path)
    entry = payload["timeframe_volatility_profile"]["BTCUSDT"]["1m"]
    assert entry["bars"] == 10
    assert entry["avg_atr"] is None  # needs atr_period + 1 bars
    assert entry["estimated_bars_to_cover_cost"] is None


def test_timeframes_subset_and_atr_period(tmp_path):
    db_path = _create_populated_db(tmp_path / "subset.db")

    payload = build_timeframe_comparison_from_db(
        db_path, timeframes=("5m",), atr_period=7, initial_equity=5000.0
    )

    assert payload["timeframes"] == ["5m"]
    assert payload["atr_period"] == 7
    assert payload["initial_equity"] == pytest.approx(5000.0)
    for per_tf in payload["timeframe_volatility_profile"].values():
        assert set(per_tf) == {"5m"}


# --- symbol/side matrix + takeaways --------------------------------------------


def test_symbol_side_matrix_and_takeaways(tmp_path):
    db_path = _create_populated_db(tmp_path / "matrix.db")

    payload = build_timeframe_comparison_from_db(db_path)
    matrix = payload["symbol_side_matrix"]

    btc_long = matrix["BTCUSDT"]["LONG"]  # p1, p2, q1
    assert btc_long["trades"] == 3
    assert btc_long["wins"] == 2
    assert btc_long["losses"] == 1
    assert btc_long["win_rate"] == pytest.approx(2 / 3)
    assert btc_long["net_pnl"] == pytest.approx(60.0)  # 50 -20 +30
    assert btc_long["gross_pnl"] == pytest.approx(63.0)
    assert btc_long["total_fees"] == pytest.approx(3.0)
    assert btc_long["avg_pnl"] == pytest.approx(20.0)

    btc_short = matrix["BTCUSDT"]["SHORT"]  # q2
    assert btc_short["trades"] == 1
    assert btc_short["net_pnl"] == pytest.approx(-40.0)
    assert btc_short["gross_pnl"] == pytest.approx(-39.0)

    eth_long = matrix["ETHUSDT"]["LONG"]  # q3, q4
    assert eth_long["trades"] == 2
    assert eth_long["net_pnl"] == pytest.approx(10.0)

    eth_short = matrix["ETHUSDT"]["SHORT"]  # p3
    assert eth_short["trades"] == 1
    assert eth_short["wins"] == 1

    takeaways = payload["executive_takeaways"]
    assert takeaways  # deterministic findings present
    assert any("Post-boundary win rate" in t for t in takeaways)
    assert any("Stop-loss exits account for 3 of 7" in t for t in takeaways)
    assert any("BTCUSDT 1m volatility covers" in t for t in takeaways)
    assert any("Strongest (symbol, side) cell: BTCUSDT LONG" in t for t in takeaways)
    assert any("Weakest (symbol, side) cell: BTCUSDT SHORT" in t for t in takeaways)

    # Fully deterministic: identical repeat payload.
    again = build_timeframe_comparison_from_db(db_path)
    assert again == payload


# --- empty / missing / invalid ---------------------------------------------------


def test_bare_and_empty_tables_return_zeroed_structures(tmp_path):
    bare = tmp_path / "bare.db"
    sqlite3.connect(str(bare)).close()

    empty = tmp_path / "empty.db"
    conn = sqlite3.connect(str(empty))
    try:
        _create_schema(conn)
        conn.commit()
    finally:
        conn.close()

    for db_path in (bare, empty):
        payload = build_timeframe_comparison_from_db(db_path)
        assert set(payload) == EXPECTED_TOP_LEVEL_KEYS
        for bucket_name in ("pre_boundary", "post_boundary", "overall"):
            assert payload["phase_comparison"][bucket_name] == _zero_bucket()
        assert payload["timeframe_volatility_profile"] == {}
        assert payload["symbol_side_matrix"] == {}
        assert payload["executive_takeaways"] == [
            "No closed trades found in trade_journal; "
            "soak-phase comparison is empty.",
            "No market_candles rows found; volatility profile unavailable.",
        ]
        json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)


def test_missing_db_and_invalid_inputs_rejected(tmp_path):
    with pytest.raises(FileNotFoundError):
        build_timeframe_comparison_from_db(tmp_path / "missing.db")

    db_path = _create_populated_db(tmp_path / "invalid.db")

    for bad_boundary in ("", "   ", "not-a-timestamp", None, 123):
        with pytest.raises(ValueError):
            build_timeframe_comparison_from_db(
                db_path, phase_boundary_time=bad_boundary
            )

    for bad_timeframes in ((), [], "1m", ["2m"], ["5min"], [123], None):
        with pytest.raises(ValueError):
            build_timeframe_comparison_from_db(db_path, timeframes=bad_timeframes)

    for bad_equity in (0.0, -5.0, float("nan"), float("inf"), True):
        with pytest.raises(ValueError):
            build_timeframe_comparison_from_db(db_path, initial_equity=bad_equity)

    for bad_period in (0, -1, 1.5, True, "14"):
        with pytest.raises(ValueError):
            build_timeframe_comparison_from_db(db_path, atr_period=bad_period)


def test_json_safety_with_non_finite_candle_data(tmp_path):
    db_path = tmp_path / "nonfinite.db"
    conn = sqlite3.connect(str(db_path))
    try:
        _create_schema(conn)
        _insert_flat_candles(conn, "BTCUSDT", "1m", price=100.0, half_range=1.0,
                             count=20, step=timedelta(minutes=1))
        # Non-finite / degenerate rows must be filtered, never poison JSON.
        conn.execute(
            """
            INSERT INTO market_candles (symbol, timeframe, open, high, low, close, volume, timestamp)
            VALUES ('BTCUSDT', '1m', 100.0, 9e999, 99.0, 9e999, 10.0, ?)
            """,
            ((BASE + timedelta(minutes=20)).isoformat(),),
        )
        conn.execute(
            """
            INSERT INTO market_candles (symbol, timeframe, open, high, low, close, volume, timestamp)
            VALUES ('BTCUSDT', '1m', 100.0, 99.0, 101.0, 100.0, 10.0, ?)
            """,
            ((BASE + timedelta(minutes=21)).isoformat(),),
        )
        conn.commit()
    finally:
        conn.close()

    payload = build_timeframe_comparison_from_db(db_path)
    encoded = json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)
    assert "Infinity" not in encoded and "NaN" not in encoded
    entry = payload["timeframe_volatility_profile"]["BTCUSDT"]["1m"]
    assert entry["bars"] == 20
    assert entry["avg_atr"] == pytest.approx(2.0)


def test_json_safe_sanitizer():
    @dataclass(frozen=True)
    class Sample:
        value: float
        label: str

    sanitized = _json_safe(
        {
            "dc": Sample(value=1.5, label="x"),
            "nan": float("nan"),
            "pos_inf": math.inf,
            "neg_inf": -math.inf,
            "tuple": (1, 2),
            7: "int-key",
        }
    )
    assert sanitized["dc"] == {"value": 1.5, "label": "x"}
    assert sanitized["nan"] is None
    assert sanitized["pos_inf"] == "inf"
    assert sanitized["neg_inf"] is None
    assert sanitized["tuple"] == [1, 2]
    assert sanitized["7"] == "int-key"
    json.dumps(sanitized, sort_keys=True, allow_nan=False)


# --- read-only guarantee ---------------------------------------------------------


def test_strict_read_only_guarantee(tmp_path):
    db_path = _create_populated_db(tmp_path / "readonly.db")
    before_hash = _file_sha256(db_path)
    before_mtime_ns = db_path.stat().st_mtime_ns

    payload = build_timeframe_comparison_from_db(db_path)
    assert payload["phase_comparison"]["overall"]["trades"] == 7

    assert _file_sha256(db_path) == before_hash
    assert db_path.stat().st_mtime_ns == before_mtime_ns
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db_path) + suffix).exists()


# --- CLI ---------------------------------------------------------------------------


def test_cli_main_markdown_and_json(tmp_path, capsys):
    db_path = _create_populated_db(tmp_path / "cli.db")

    assert main(["--db", str(db_path)]) == 0
    markdown = capsys.readouterr().out
    assert "Multi-Timeframe & Soak-Phase Comparison" in markdown
    assert "Executive Takeaways" in markdown
    assert "Phase Comparison" in markdown
    assert "Timeframe Volatility Profile" in markdown
    assert "Symbol / Side Matrix" in markdown
    assert "pre_boundary" in markdown
    assert "BTCUSDT" in markdown
    assert "LONG" in markdown

    assert (
        main(
            [
                "--db",
                str(db_path),
                "--boundary",
                "2026-12-15T17:40:00Z",
                "--timeframes",
                "1m,5m",
                "--initial-equity",
                "5000",
                "--atr-period",
                "7",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == EXPECTED_TOP_LEVEL_KEYS
    assert payload["timeframes"] == ["1m", "5m"]
    assert payload["atr_period"] == 7
    assert payload["initial_equity"] == pytest.approx(5000.0)
    assert payload["phase_comparison"]["post_boundary"]["trades"] == 4


def test_cli_subprocess_module_entrypoint(tmp_path):
    db_path = _create_populated_db(tmp_path / "subprocess.db")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.analysis.timeframe_comparison",
            "--db",
            str(db_path),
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
    assert set(payload) == EXPECTED_TOP_LEVEL_KEYS
    assert payload["phase_comparison"]["overall"]["trades"] == 7
    assert payload["timeframe_volatility_profile"]["BTCUSDT"]["15m"]["bars"] == 20
    assert payload["symbol_side_matrix"]["BTCUSDT"]["LONG"]["net_pnl"] == (
        pytest.approx(60.0)
    )
