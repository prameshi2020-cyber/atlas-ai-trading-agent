from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from app.dashboard_data import (
    read_market_candles,
    read_market_overview,
    read_market_symbols,
    read_paper_portfolio,
)


def make_database(path):
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE market_candles (
            id INTEGER PRIMARY KEY,
            symbol TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume REAL NOT NULL,
            timestamp TEXT NOT NULL
        );
        CREATE TABLE market_ticks (
            id INTEGER PRIMARY KEY,
            symbol TEXT NOT NULL,
            price REAL NOT NULL,
            timestamp TEXT NOT NULL,
            price_change_24h REAL,
            high_24h REAL,
            low_24h REAL,
            volume_24h REAL
        );
        CREATE TABLE paper_account (id INTEGER PRIMARY KEY, cash REAL NOT NULL);
        CREATE TABLE paper_positions (symbol TEXT PRIMARY KEY, quantity REAL NOT NULL);
        INSERT INTO market_candles VALUES
            (1, 'BTCUSDT', '1m', 100, 110, 95, 105, 12, '2026-12-23T10:00:00+00:00'),
            (2, 'BTCUSDT', '1m', 105, 115, 101, 112, 14, '2026-12-23T10:01:00+00:00'),
            (3, 'ETHUSDT', '5m', 20, 22, 19, 21, 5, '2026-12-23T10:00:00+00:00');
        INSERT INTO market_ticks VALUES
            (1, 'BTCUSDT', 112, '2026-12-23T10:01:00+00:00', 2.5, 120, 90, 500);
        INSERT INTO paper_account VALUES (1, 1000);
        INSERT INTO paper_positions VALUES ('BTCUSDT', 2);
        INSERT INTO paper_positions VALUES ('SOLUSDT', 3);
        """
    )
    now = datetime.now(timezone.utc)
    connection.execute("UPDATE market_candles SET timestamp=? WHERE id=1", (now.isoformat(),))
    connection.execute("UPDATE market_candles SET timestamp=? WHERE id=2", ((now + timedelta(seconds=1)).isoformat(),))
    connection.execute("UPDATE market_candles SET timestamp=? WHERE id=3", (now.isoformat(),))
    connection.execute("UPDATE market_ticks SET timestamp=? WHERE id=1", ((now + timedelta(seconds=2)).isoformat(),))
    connection.commit()
    connection.close()


def test_read_market_symbols_and_candles_are_ordered_and_bounded(tmp_path):
    path = tmp_path / "atlas.sqlite"
    make_database(path)

    symbols = read_market_symbols(path)
    assert symbols["symbols"] == ["BTCUSDT", "ETHUSDT"]
    assert symbols["timeframes"] == ["1m", "5m"]

    result = read_market_candles(
        symbol="btcusdt",
        timeframe="1m",
        limit=10,
        database_path=path,
    )
    assert result["count"] == 2
    assert [row["close"] for row in result["candles"]] == [105, 112]
    assert result["candles"][-1]["close"] == 112


def test_read_market_candles_rejects_bad_query_parameters(tmp_path):
    path = tmp_path / "atlas.sqlite"
    make_database(path)

    try:
        read_market_candles(symbol="BTC/USDT", timeframe="1m", database_path=path)
    except ValueError as exc:
        assert "symbol" in str(exc)
    else:
        raise AssertionError("invalid symbol was accepted")

    try:
        read_market_candles(symbol="BTCUSDT", timeframe="2m", database_path=path)
    except ValueError as exc:
        assert "timeframe" in str(exc)
    else:
        raise AssertionError("unsupported timeframe was accepted")


def test_read_paper_portfolio_marks_equity_only_when_all_prices_exist(tmp_path):
    path = tmp_path / "atlas.sqlite"
    make_database(path)

    result = read_paper_portfolio(path)
    assert result["status"] == "PARTIAL"
    assert result["cash"] == 1000
    assert result["equity"] is None
    assert result["missing_prices"] == ["SOLUSDT"]
    assert result["positions"][0]["mark_price"] == 112


def test_read_paper_portfolio_computes_marked_equity_when_prices_exist(tmp_path):
    path = tmp_path / "atlas.sqlite"
    make_database(path)
    connection = sqlite3.connect(path)
    connection.execute(
        "INSERT INTO market_ticks "
        "(id,symbol,price,timestamp,price_change_24h,high_24h,low_24h,volume_24h) "
        "VALUES (2,'SOLUSDT',21,?,0,21,21,100)",
        (datetime.now(timezone.utc).isoformat(),),
    )
    connection.commit()
    connection.close()

    result = read_paper_portfolio(path)
    assert result["status"] == "HEALTHY"
    assert result["equity"] == 1000 + (2 * 112) + (3 * 21)


def test_dashboard_data_does_not_create_a_missing_database(tmp_path):
    path = tmp_path / "not-created.sqlite"
    assert read_market_symbols(path)["available"] is False
    assert read_paper_portfolio(path)["status"] == "NOT_INITIALIZED"
    assert not path.exists()


def test_read_market_overview_returns_latest_ticker_per_symbol(tmp_path):
    path = tmp_path / "atlas.sqlite"
    make_database(path)
    connection = sqlite3.connect(path)
    connection.execute(
        "INSERT INTO market_ticks (id,symbol,price,timestamp,price_change_24h,high_24h,low_24h,volume_24h) "
        "VALUES (2,'BTCUSDT',113,?,3.1,121,91,510)",
        ((datetime.now(timezone.utc) + timedelta(seconds=3)).isoformat(),),
    )
    connection.commit()
    connection.close()

    result = read_market_overview(path)
    assert result["available"] is True
    assert len(result["symbols"]) == 1
    assert result["symbols"][0]["price"] == 113
    assert result["symbols"][0]["change_24h"] == 3.1


def test_stale_ticker_snapshot_is_explicitly_flagged(tmp_path):
    path = tmp_path / "atlas.sqlite"
    make_database(path)
    connection = sqlite3.connect(path)
    connection.execute(
        "UPDATE market_ticks SET timestamp='2020-01-01T00:00:00+00:00'"
    )
    connection.commit()
    connection.close()

    result = read_market_overview(path)
    assert result["status"] == "STALE"
    assert result["symbols"][0]["stale"] is True


def test_stale_portfolio_marks_do_not_look_healthy(tmp_path):
    path = tmp_path / "atlas.sqlite"
    make_database(path)
    connection = sqlite3.connect(path)
    connection.execute(
        "INSERT INTO market_ticks (id,symbol,price,timestamp) VALUES (2,'SOLUSDT',21,'2020-01-01T00:00:00+00:00')"
    )
    connection.execute(
        "UPDATE market_ticks SET timestamp='2020-01-01T00:00:00+00:00'"
    )
    connection.commit()
    connection.close()

    result = read_paper_portfolio(path)
    assert result["status"] == "STALE"
    assert result["equity"] is not None
    assert result["equity_is_stale"] is True
    assert result["valuation_note"] and "not a current valuation" in result["valuation_note"]

def make_risk_database(path, *, stale=False, mismatch=False):
    import sqlite3
    from datetime import datetime, timedelta, timezone
    connection = sqlite3.connect(path)
    connection.executescript("""
        CREATE TABLE risk_state (
            id INTEGER PRIMARY KEY, equity_peak REAL, day_start_equity REAL,
            realized_daily_pnl REAL, concurrent_positions INTEGER,
            current_day TEXT, halted INTEGER, halt_reason TEXT, last_known_equity REAL
        );
        CREATE TABLE positions (
            symbol TEXT PRIMARY KEY, side TEXT, quantity REAL, entry_price REAL,
            entry_time TEXT, stop_price REAL
        );
        CREATE TABLE trade_journal (
            id INTEGER PRIMARY KEY, symbol TEXT, side TEXT, pnl REAL, fee REAL,
            exit_reason TEXT, exit_time TEXT
        );
        CREATE TABLE pending_intents (
            intent_id TEXT PRIMARY KEY, symbol TEXT, side TEXT, status TEXT,
            decision_timestamp TEXT, created_at TEXT, updated_at TEXT, reason TEXT
        );
    """)
    now = datetime.now(timezone.utc)
    ts = (now - timedelta(days=3) if stale else now).isoformat()
    day = (now - timedelta(days=3)).date().isoformat() if stale else now.date().isoformat()
    connection.execute(
        "INSERT INTO risk_state VALUES (1,1000,1000,-10,?, ?,0,NULL,950)",
        (2 if mismatch else 1, day),
    )
    connection.execute(
        "INSERT INTO positions VALUES ('BTCUSDT','LONG',0.01,50000,?,49000)", (ts,)
    )
    connection.execute(
        "INSERT INTO trade_journal VALUES (1,'BTCUSDT','LONG',-12,2,'stop loss',?)", (ts,)
    )
    connection.execute(
        "INSERT INTO pending_intents VALUES ('i1','ETHUSDT','SHORT','EXPIRED',?,?,?,'test')",
        (ts, ts, ts),
    )
    connection.commit()
    connection.close()


def test_read_risk_strategy_overview_reports_metrics_and_history(tmp_path):
    from app.dashboard_data import read_risk_strategy_overview
    path = tmp_path / "risk.sqlite"
    make_risk_database(path)
    result = read_risk_strategy_overview(path)
    assert result["available"] is True
    assert result["status"] == "HEALTHY"
    assert result["drawdown_pct"] == 5.0
    assert result["daily_loss_pct"] == 1.0
    assert result["open_positions_count"] == 1
    assert result["position_count_mismatch"] is False
    assert result["journal_30"]["losses"] == 1
    assert result["journal_30"]["current_losing_streak"] == 1
    assert result["recent_intents"][0]["status"] == "EXPIRED"


def test_read_risk_strategy_flags_stale_state_and_counter_mismatch(tmp_path):
    from app.dashboard_data import read_risk_strategy_overview
    path = tmp_path / "risk.sqlite"
    make_risk_database(path, stale=True, mismatch=True)
    result = read_risk_strategy_overview(path)
    assert result["status"] == "STALE"
    assert result["position_count_mismatch"] is True
    assert any("older than 24 hours" in reason for reason in result["stale_reasons"])
    assert any("differs from open positions" in reason for reason in result["stale_reasons"])
