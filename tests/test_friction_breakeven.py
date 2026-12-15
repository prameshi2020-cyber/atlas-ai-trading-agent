import hashlib
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.analysis.friction_breakeven import (
    build_friction_breakeven_from_db,
    format_friction_breakeven_markdown,
    main,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASE_TIME = datetime(2026, 12, 15, tzinfo=timezone.utc)


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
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
        );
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
        """
    )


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


def _insert_trade(conn, symbol, quantity, entry_price, fee, pnl, status="CLOSED"):
    conn.execute(
        """
        INSERT INTO trade_journal (
            symbol, side, quantity, entry_price, exit_price,
            entry_time, exit_time, pnl, fee, status
        ) VALUES (?, 'LONG', ?, ?, ?, '2026-12-15T00:00:00+00:00',
                  '2026-12-15T01:00:00+00:00', ?, ?, ?)
        """,
        (symbol, quantity, entry_price, entry_price, pnl, fee, status),
    )


def _create_populated_db(path: Path) -> Path:
    conn = sqlite3.connect(str(path))
    try:
        _create_schema(conn)
        _insert_leg_pattern(conn, "BTCUSDT", step=0.5, half_range=0.5)
        _insert_leg_pattern(conn, "ETHUSDT", step=3.0, half_range=2.0)
        # BTC: two closed trades, notional 4500 each.
        _insert_trade(conn, "BTCUSDT", 0.1, 45000.0, fee=4.5, pnl=49.5)
        _insert_trade(conn, "BTCUSDT", 0.1, 45000.0, fee=9.0, pnl=-22.5)
        # ETH: one closed trade, notional 3000.
        _insert_trade(conn, "ETHUSDT", 2.0, 1500.0, fee=2.0, pnl=38.0)
        # OPEN row must be excluded everywhere.
        _insert_trade(conn, "SOLUSDT", 1.0, 100.0, fee=999.0, pnl=999.0, status="OPEN")
        conn.commit()
    finally:
        conn.close()
    return path


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_round_trip_breakeven_math(tmp_path):
    db_path = _create_populated_db(tmp_path / "breakeven.db")

    payload = build_friction_breakeven_from_db(db_path)
    # (2*0.001 + 2*(5/10000)) * 100 = 0.30%
    assert payload["configured_round_trip_breakeven_pct"] == pytest.approx(0.30)

    payload = build_friction_breakeven_from_db(db_path, fee_rate=0.002, slippage_bps=10.0)
    # (2*0.002 + 2*(10/10000)) * 100 = 0.60%
    assert payload["configured_round_trip_breakeven_pct"] == pytest.approx(0.60)

    payload = build_friction_breakeven_from_db(
        db_path, fee_rate=0.0, slippage_bps=0.0, symbols=["BTCUSDT"]
    )
    assert payload["configured_round_trip_breakeven_pct"] == pytest.approx(0.0)
    # Zero breakeven -> ratio undefined (None), values still reported.
    entry = payload["volatility_vs_friction"]["BTCUSDT"]["1m"]
    assert entry["avg_atr_pct"] is not None
    assert entry["atr_to_breakeven_ratio"] is None


def test_realized_journal_friction_percentages(tmp_path):
    db_path = _create_populated_db(tmp_path / "journal.db")

    payload = build_friction_breakeven_from_db(db_path)
    realized = payload["realized_journal_friction"]

    btc = realized["by_symbol"]["BTCUSDT"]
    assert btc["trades"] == 2
    assert btc["avg_notional"] == pytest.approx(4500.0)
    # fee pcts: 4.5/4500*100=0.1, 9/4500*100=0.2 -> mean 0.15
    assert btc["avg_fee_pct"] == pytest.approx(0.15)
    # net pcts: 49.5/4500*100=1.1, -22.5/4500*100=-0.5 -> mean 0.3
    assert btc["avg_net_pnl_pct"] == pytest.approx(0.3)
    # gross = net + fee per trade -> mean 0.45
    assert btc["avg_gross_pnl_pct"] == pytest.approx(0.45)

    eth = realized["by_symbol"]["ETHUSDT"]
    assert eth["trades"] == 1
    assert eth["avg_notional"] == pytest.approx(3000.0)
    assert eth["avg_fee_pct"] == pytest.approx(2.0 / 3000.0 * 100.0)
    assert eth["avg_net_pnl_pct"] == pytest.approx(38.0 / 3000.0 * 100.0)
    assert eth["avg_gross_pnl_pct"] == pytest.approx(40.0 / 3000.0 * 100.0)

    # OPEN SOL row excluded; symbols=None auto-discovers journal symbols.
    assert "SOLUSDT" not in realized["by_symbol"]

    overall = realized["overall"]
    assert overall["trades"] == 3
    assert overall["avg_notional"] == pytest.approx(4000.0)
    assert overall["avg_fee_pct"] == pytest.approx(
        (0.1 + 0.2 + 2.0 / 3000.0 * 100.0) / 3
    )
    assert overall["avg_net_pnl_pct"] == pytest.approx(
        (1.1 - 0.5 + 38.0 / 3000.0 * 100.0) / 3
    )
    assert overall["avg_gross_pnl_pct"] == pytest.approx(
        overall["avg_net_pnl_pct"] + overall["avg_fee_pct"]
    )


def test_explicit_symbols_filter(tmp_path):
    db_path = _create_populated_db(tmp_path / "filter.db")

    payload = build_friction_breakeven_from_db(db_path, symbols=["BTCUSDT", "SOLUSDT"])

    realized = payload["realized_journal_friction"]
    assert set(realized["by_symbol"]) == {"BTCUSDT", "SOLUSDT"}
    assert realized["overall"]["trades"] == 2
    # Requested but trade-less symbol present with None averages.
    assert realized["by_symbol"]["SOLUSDT"]["trades"] == 0
    assert realized["by_symbol"]["SOLUSDT"]["avg_fee_pct"] is None

    assert set(payload["volatility_vs_friction"]) == {"BTCUSDT", "SOLUSDT"}


def test_volatility_vs_friction_ratios_across_timeframes(tmp_path):
    db_path = _create_populated_db(tmp_path / "volatility.db")

    payload = build_friction_breakeven_from_db(db_path)
    volatility = payload["volatility_vs_friction"]

    btc_1m = volatility["BTCUSDT"]["1m"]
    assert btc_1m["bars"] == 300
    assert btc_1m["avg_atr"] == pytest.approx(1.5, abs=0.05)
    assert btc_1m["avg_close"] == pytest.approx(107.68, abs=1.0)
    assert 1.2 < btc_1m["avg_atr_pct"] < 1.6
    assert btc_1m["atr_to_breakeven_ratio"] >= 1.0
    assert btc_1m["atr_to_breakeven_ratio"] == pytest.approx(
        btc_1m["avg_atr_pct"] / 0.30, rel=1e-9
    )

    btc_5m = volatility["BTCUSDT"]["5m"]
    assert btc_5m["bars"] == 60
    assert btc_5m["avg_atr"] > btc_1m["avg_atr"]
    assert btc_5m["atr_to_breakeven_ratio"] >= 1.0

    # 15m has only 20 bars: ATR(14) still defined on the last 7 rows.
    btc_15m = volatility["BTCUSDT"]["15m"]
    assert btc_15m["bars"] == 20
    assert btc_15m["avg_atr"] is not None and btc_15m["avg_atr"] > 0.0
    assert btc_15m["atr_to_breakeven_ratio"] >= 1.0

    eth_1m = volatility["ETHUSDT"]["1m"]
    assert eth_1m["avg_atr"] == pytest.approx(7.0, abs=0.05)
    assert eth_1m["atr_to_breakeven_ratio"] > btc_1m["atr_to_breakeven_ratio"]

    # SOL has no candles: bars 0, averages and ratio None.
    sol_1m = volatility["SOLUSDT"]["1m"]
    assert sol_1m == {
        "bars": 0,
        "avg_close": None,
        "avg_atr": None,
        "avg_atr_pct": None,
        "atr_to_breakeven_ratio": None,
    }

    json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)


def test_missing_tables_and_empty_db_handling(tmp_path):
    empty_db = tmp_path / "empty.db"
    sqlite3.connect(str(empty_db)).close()

    payload = build_friction_breakeven_from_db(empty_db)

    assert payload["configured_round_trip_breakeven_pct"] == pytest.approx(0.30)
    realized = payload["realized_journal_friction"]
    assert realized["overall"] == {
        "trades": 0,
        "avg_notional": None,
        "avg_fee_pct": None,
        "avg_net_pnl_pct": None,
        "avg_gross_pnl_pct": None,
    }
    assert realized["by_symbol"] == {}
    for symbol in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        for timeframe in ("1m", "5m", "15m"):
            entry = payload["volatility_vs_friction"][symbol][timeframe]
            assert entry["bars"] == 0
            assert entry["avg_atr_pct"] is None
            assert entry["atr_to_breakeven_ratio"] is None


def test_missing_db_rejected(tmp_path):
    with pytest.raises(FileNotFoundError):
        build_friction_breakeven_from_db(tmp_path / "missing.db")


def test_strict_read_only_guarantee(tmp_path):
    db_path = _create_populated_db(tmp_path / "readonly.db")
    before_hash = _file_sha256(db_path)
    before_mtime_ns = db_path.stat().st_mtime_ns

    payload = build_friction_breakeven_from_db(db_path)
    assert payload["realized_journal_friction"]["overall"]["trades"] == 3

    assert _file_sha256(db_path) == before_hash
    assert db_path.stat().st_mtime_ns == before_mtime_ns
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db_path) + suffix).exists()


def test_markdown_format(tmp_path):
    db_path = _create_populated_db(tmp_path / "markdown.db")
    payload = build_friction_breakeven_from_db(db_path)

    markdown = format_friction_breakeven_markdown(payload, db_path=db_path)

    assert "Friction Breakeven" in markdown
    assert "Realized Journal Friction" in markdown
    assert "Volatility vs Friction" in markdown
    assert "0.3000%" in markdown
    assert "BTCUSDT" in markdown
    assert "overall" in markdown


def test_cli_main_markdown_and_json(tmp_path, capsys):
    db_path = _create_populated_db(tmp_path / "cli.db")

    assert (
        main(
            [
                "--db",
                str(db_path),
                "--symbols",
                "BTCUSDT,ETHUSDT",
                "--timeframes",
                "1m,5m,15m",
            ]
        )
        == 0
    )
    markdown = capsys.readouterr().out
    assert "Realized Journal Friction" in markdown
    assert "Volatility vs Friction" in markdown
    assert "BTCUSDT" in markdown

    assert (
        main(["--db", str(db_path), "--symbols", "BTCUSDT", "--json"]) == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["configured_round_trip_breakeven_pct"] == pytest.approx(0.30)
    assert payload["realized_journal_friction"]["overall"]["trades"] == 2
    assert payload["volatility_vs_friction"]["BTCUSDT"]["5m"]["bars"] == 60


def test_cli_subprocess_module_entrypoint(tmp_path):
    db_path = _create_populated_db(tmp_path / "subprocess.db")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.analysis.friction_breakeven",
            "--db",
            str(db_path),
            "--symbols",
            "BTCUSDT,ETHUSDT",
            "--timeframes",
            "1m,5m,15m",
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
    assert payload["configured_round_trip_breakeven_pct"] == pytest.approx(0.30)
    assert payload["volatility_vs_friction"]["ETHUSDT"]["1m"]["avg_atr"] == pytest.approx(
        7.0, abs=0.05
    )
    assert payload["volatility_vs_friction"]["BTCUSDT"]["15m"]["bars"] == 20
