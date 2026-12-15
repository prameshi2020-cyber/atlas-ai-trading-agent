import hashlib
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.analysis.regime_audit import build_regime_audit_from_db, main

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASE_TIME = datetime(2026, 12, 15, tzinfo=timezone.utc)


def _ts(hour: int, minute: int) -> str:
    return f"2026-12-15T{hour:02d}:{minute:02d}:00+00:00"


def _zero_bucket(*, with_atr: bool) -> dict:
    bucket = {
        "trades": 0,
        "wins": 0,
        "losses": 0,
        "win_rate": 0.0,
        "net_pnl": 0.0,
        "total_fees": 0.0,
        "gross_pnl": 0.0,
        "avg_pnl": 0.0,
    }
    if with_atr:
        bucket["avg_entry_atr_pct"] = None
    return bucket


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


def _insert_phase_candles(conn, symbol, hour, *, step, half_range, candles=60, leg=10, start_price):
    price = start_price
    for j in range(candles):
        direction = step if (j // leg) % 2 == 0 else -step
        open_ = price
        close = price + direction
        ts = BASE_TIME + timedelta(hours=hour, minutes=j)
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
                ts.isoformat(),
            ),
        )
        price = close
    return price


def _insert_trade(conn, symbol, side, entry_time, exit_time, pnl, fee, status="CLOSED"):
    conn.execute(
        """
        INSERT INTO trade_journal (
            symbol, side, quantity, entry_price, exit_price,
            entry_time, exit_time, pnl, fee, status
        ) VALUES (?, ?, 1.0, 100.0, 100.0, ?, ?, ?, ?, ?)
        """,
        (symbol, side, entry_time, exit_time, pnl, fee, status),
    )


def _create_populated_db(path: Path) -> Path:
    conn = sqlite3.connect(str(path))
    try:
        _create_schema(conn)
        # Three BTC volatility phases aligned to session hours:
        # 00:00 low-vol (ATR% ~1.1), 08:00 mid-vol (~3.5), 16:00 high-vol (~8.5).
        price = _insert_phase_candles(
            conn, "BTCUSDT", 0, step=0.1, half_range=0.5, start_price=100.0
        )
        price = _insert_phase_candles(
            conn, "BTCUSDT", 8, step=1.0, half_range=1.5, start_price=price
        )
        _insert_phase_candles(
            conn, "BTCUSDT", 16, step=2.0, half_range=4.0, start_price=price
        )

        # Asia (00-08): two covered low-vol trades + one pre-warmup trade.
        _insert_trade(conn, "BTCUSDT", "LONG", _ts(0, 20), _ts(0, 40), pnl=10.0, fee=1.0)
        _insert_trade(conn, "BTCUSDT", "LONG", _ts(0, 45), _ts(0, 55), pnl=-5.0, fee=0.5)
        _insert_trade(conn, "BTCUSDT", "LONG", _ts(0, 5), _ts(0, 15), pnl=2.0, fee=0.2)
        # Europe (08-16): two covered mid-vol trades + ETH with no candles.
        _insert_trade(conn, "BTCUSDT", "SHORT", _ts(8, 20), _ts(8, 40), pnl=20.0, fee=2.0)
        _insert_trade(conn, "BTCUSDT", "SHORT", _ts(8, 50), _ts(9, 5), pnl=-8.0, fee=1.0)
        _insert_trade(conn, "ETHUSDT", "LONG", _ts(10, 20), _ts(10, 25), pnl=-3.0, fee=0.3)
        # US (16-24): two covered high-vol trades.
        _insert_trade(conn, "BTCUSDT", "LONG", _ts(16, 20), _ts(16, 40), pnl=-15.0, fee=1.5)
        _insert_trade(conn, "BTCUSDT", "LONG", _ts(16, 50), _ts(17, 5), pnl=30.0, fee=3.0)
        # Unknown session (unparseable entry) + ignored OPEN row.
        _insert_trade(conn, "BTCUSDT", "LONG", "bad-time", _ts(1, 30), pnl=7.0, fee=0.7)
        _insert_trade(
            conn, "BTCUSDT", "LONG", _ts(8, 20), _ts(8, 40),
            pnl=999.0, fee=9.9, status="OPEN",
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_utc_session_bucketing(tmp_path):
    db_path = _create_populated_db(tmp_path / "sessions.db")

    payload = build_regime_audit_from_db(db_path)
    sessions = payload["by_session"]

    asia = sessions["asia_00_08"]
    assert asia["trades"] == 3
    assert asia["wins"] == 2
    assert asia["losses"] == 1
    assert asia["win_rate"] == pytest.approx(2 / 3)
    assert asia["net_pnl"] == pytest.approx(7.0)
    assert asia["total_fees"] == pytest.approx(1.7)
    assert asia["gross_pnl"] == pytest.approx(8.7)
    assert asia["avg_pnl"] == pytest.approx(7.0 / 3)

    europe = sessions["europe_08_16"]
    assert europe["trades"] == 3  # includes ETH trade (no ETH candles)
    assert europe["wins"] == 1
    assert europe["losses"] == 2
    assert europe["win_rate"] == pytest.approx(1 / 3)
    assert europe["net_pnl"] == pytest.approx(9.0)
    assert europe["total_fees"] == pytest.approx(3.3)
    assert europe["gross_pnl"] == pytest.approx(12.3)
    assert europe["avg_pnl"] == pytest.approx(3.0)

    us = sessions["us_16_24"]
    assert us["trades"] == 2
    assert us["wins"] == 1
    assert us["losses"] == 1
    assert us["win_rate"] == pytest.approx(0.5)
    assert us["net_pnl"] == pytest.approx(15.0)
    assert us["total_fees"] == pytest.approx(4.5)
    assert us["gross_pnl"] == pytest.approx(19.5)
    assert us["avg_pnl"] == pytest.approx(7.5)

    unknown = sessions["unknown"]
    assert unknown["trades"] == 1
    assert unknown["wins"] == 1
    assert unknown["losses"] == 0
    assert unknown["win_rate"] == pytest.approx(1.0)
    assert unknown["net_pnl"] == pytest.approx(7.0)
    assert unknown["gross_pnl"] == pytest.approx(7.7)
    assert unknown["avg_pnl"] == pytest.approx(7.0)


def test_volatility_regime_tertile_classification(tmp_path):
    db_path = _create_populated_db(tmp_path / "regimes.db")

    payload = build_regime_audit_from_db(db_path)
    regimes = payload["by_volatility_regime"]
    tertiles = payload["atr_pct_tertiles"]

    assert tertiles["tertile_1"] is not None and tertiles["tertile_2"] is not None
    assert tertiles["tertile_1"] < tertiles["tertile_2"]

    low = regimes["low_vol"]
    assert low["trades"] == 2
    assert low["wins"] == 1 and low["losses"] == 1
    assert low["win_rate"] == pytest.approx(0.5)
    assert low["net_pnl"] == pytest.approx(5.0)
    assert low["total_fees"] == pytest.approx(1.5)
    assert low["gross_pnl"] == pytest.approx(6.5)
    assert low["avg_pnl"] == pytest.approx(2.5)
    assert 0.8 < low["avg_entry_atr_pct"] < 1.4

    mid = regimes["mid_vol"]
    assert mid["trades"] == 2
    assert mid["net_pnl"] == pytest.approx(12.0)
    assert mid["total_fees"] == pytest.approx(3.0)
    assert mid["gross_pnl"] == pytest.approx(15.0)
    assert mid["avg_pnl"] == pytest.approx(6.0)
    assert 2.5 < mid["avg_entry_atr_pct"] < 5.0

    high = regimes["high_vol"]
    assert high["trades"] == 2
    assert high["net_pnl"] == pytest.approx(15.0)
    assert high["total_fees"] == pytest.approx(4.5)
    assert high["gross_pnl"] == pytest.approx(19.5)
    assert high["avg_pnl"] == pytest.approx(7.5)
    assert high["avg_entry_atr_pct"] > 6.0

    # ATR% ordering across regimes is strictly increasing.
    assert (
        low["avg_entry_atr_pct"] < mid["avg_entry_atr_pct"] < high["avg_entry_atr_pct"]
    )

    # Unclassified: pre-warmup 00:05 trade, no-candle ETH trade, bad entry.
    unclassified = regimes["unclassified"]
    assert unclassified["trades"] == 3
    assert unclassified["wins"] == 2
    assert unclassified["losses"] == 1
    assert unclassified["win_rate"] == pytest.approx(2 / 3)
    assert unclassified["net_pnl"] == pytest.approx(6.0)
    assert unclassified["total_fees"] == pytest.approx(1.2)
    assert unclassified["gross_pnl"] == pytest.approx(7.2)
    assert unclassified["avg_entry_atr_pct"] is None

    json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)


def test_since_exit_time_filtering(tmp_path):
    db_path = _create_populated_db(tmp_path / "since.db")

    payload = build_regime_audit_from_db(
        db_path, since_exit_time="2026-12-15T08:00:00+00:00"
    )

    # Asia exits (00:15/00:40/00:55) and the bad-entry trade (exit 01:30)
    # all precede 08:00 and drop out; Europe/US/ETH remain.
    assert payload["by_session"]["asia_00_08"] == _zero_bucket(with_atr=False)
    assert payload["by_session"]["unknown"] == _zero_bucket(with_atr=False)
    assert payload["by_session"]["europe_08_16"]["trades"] == 3
    assert payload["by_session"]["europe_08_16"]["net_pnl"] == pytest.approx(9.0)
    assert payload["by_session"]["us_16_24"]["trades"] == 2
    assert payload["by_session"]["us_16_24"]["net_pnl"] == pytest.approx(15.0)

    regimes = payload["by_volatility_regime"]
    covered = (
        regimes["low_vol"]["trades"]
        + regimes["mid_vol"]["trades"]
        + regimes["high_vol"]["trades"]
    )
    assert covered == 4
    assert regimes["unclassified"]["trades"] == 1  # ETH trade only
    assert regimes["unclassified"]["net_pnl"] == pytest.approx(-3.0)


def test_empty_and_missing_tables(tmp_path):
    bare = tmp_path / "bare.db"
    sqlite3.connect(str(bare)).close()
    payload = build_regime_audit_from_db(bare)
    assert payload["by_session"] == {
        name: _zero_bucket(with_atr=False)
        for name in ("asia_00_08", "europe_08_16", "us_16_24", "unknown")
    }
    assert payload["by_volatility_regime"] == {
        name: _zero_bucket(with_atr=True)
        for name in ("low_vol", "mid_vol", "high_vol", "unclassified")
    }
    assert payload["atr_pct_tertiles"] == {"tertile_1": None, "tertile_2": None}

    # Journal present but no candles table: sessions populate,
    # every trade is unclassified.
    journal_only = tmp_path / "journal_only.db"
    conn = sqlite3.connect(str(journal_only))
    try:
        _create_schema(conn)
        conn.execute("DROP TABLE market_candles")
        _insert_trade(conn, "BTCUSDT", "LONG", _ts(9, 30), _ts(9, 40), pnl=4.0, fee=0.4)
        conn.commit()
    finally:
        conn.close()
    payload = build_regime_audit_from_db(journal_only)
    assert payload["by_session"]["europe_08_16"]["trades"] == 1
    assert payload["by_session"]["europe_08_16"]["net_pnl"] == pytest.approx(4.0)
    assert payload["by_volatility_regime"]["unclassified"]["trades"] == 1
    assert payload["atr_pct_tertiles"] == {"tertile_1": None, "tertile_2": None}


def test_missing_db_and_invalid_inputs_rejected(tmp_path):
    with pytest.raises(FileNotFoundError):
        build_regime_audit_from_db(tmp_path / "missing.db")

    db_path = _create_populated_db(tmp_path / "invalid.db")
    with pytest.raises(ValueError):
        build_regime_audit_from_db(db_path, since_exit_time="not-a-timestamp")
    with pytest.raises(ValueError):
        build_regime_audit_from_db(db_path, atr_period=0)


def test_strict_read_only_guarantee(tmp_path):
    db_path = _create_populated_db(tmp_path / "readonly.db")
    before_hash = _file_sha256(db_path)
    before_mtime_ns = db_path.stat().st_mtime_ns

    payload = build_regime_audit_from_db(db_path)
    assert payload["by_volatility_regime"]["low_vol"]["trades"] == 2

    assert _file_sha256(db_path) == before_hash
    assert db_path.stat().st_mtime_ns == before_mtime_ns
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db_path) + suffix).exists()


def test_cli_main_markdown_and_json(tmp_path, capsys):
    db_path = _create_populated_db(tmp_path / "cli.db")

    assert main(["--db", str(db_path)]) == 0
    markdown = capsys.readouterr().out
    assert "Session & Volatility Regime" in markdown
    assert "asia_00_08" in markdown
    assert "europe_08_16" in markdown
    assert "us_16_24" in markdown
    assert "low_vol" in markdown
    assert "high_vol" in markdown
    assert "unclassified" in markdown

    assert (
        main(
            [
                "--db",
                str(db_path),
                "--since",
                "2026-12-15T08:00:00+00:00",
                "--atr-period",
                "14",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["by_session"]["asia_00_08"]["trades"] == 0
    assert payload["by_session"]["us_16_24"]["trades"] == 2
    assert payload["by_volatility_regime"]["unclassified"]["trades"] == 1


def test_cli_subprocess_module_entrypoint(tmp_path):
    db_path = _create_populated_db(tmp_path / "subprocess.db")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.analysis.regime_audit",
            "--db",
            str(db_path),
            "--atr-period",
            "14",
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
    assert payload["by_session"]["asia_00_08"]["net_pnl"] == pytest.approx(7.0)
    assert payload["by_volatility_regime"]["high_vol"]["trades"] == 2
    assert payload["by_volatility_regime"]["unclassified"]["trades"] == 3
