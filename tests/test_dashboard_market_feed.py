from datetime import datetime, timedelta, timezone
import sqlite3

from app import dashboard_data


def _db(path, timestamp, count=80):
    conn = sqlite3.connect(path)
    conn.execute("""
        CREATE TABLE market_candles (
            id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, timeframe TEXT,
            open REAL, high REAL, low REAL, close REAL, volume REAL, timestamp TEXT
        )
    """)
    stamp = datetime.fromisoformat(timestamp)
    rows = []
    for i in range(count):
        t = (stamp - timedelta(minutes=count-i-1)).isoformat()
        close = 100 + i * 0.1
        rows.append(("BTCUSDT", "1m", close, close+1, close-1, close, 1000, t))
    conn.executemany("""
        INSERT INTO market_candles(symbol,timeframe,open,high,low,close,volume,timestamp)
        VALUES(?,?,?,?,?,?,?,?)
    """, rows)
    conn.commit()
    conn.close()


def test_dashboard_prefers_fresh_feed_without_touching_primary_db(tmp_path, monkeypatch):
    primary = tmp_path / "primary.sqlite"
    feed = tmp_path / "market_feed.sqlite"
    now = datetime.now(timezone.utc)
    _db(primary, (now - timedelta(days=4)).isoformat())
    _db(feed, (now - timedelta(minutes=2)).isoformat())
    monkeypatch.setattr(dashboard_data, "DATABASE_PATH", primary)
    monkeypatch.setattr(dashboard_data, "MARKET_FEED_DATABASE_PATH", feed)

    result = dashboard_data.read_market_candles(
        symbol="BTCUSDT", timeframe="1m", limit=80, database_path=primary
    )
    assert result["source"] == "market_feed"
    assert result["stale"] is False
    assert result["count"] == 80

    symbols = dashboard_data.read_market_symbols(primary)
    assert symbols["symbols"] == ["BTCUSDT"]
    assert "1m" in symbols["timeframes"]


def test_dashboard_does_not_replace_primary_with_stale_feed(tmp_path, monkeypatch):
    primary = tmp_path / "primary.sqlite"
    feed = tmp_path / "market_feed.sqlite"
    now = datetime.now(timezone.utc)
    _db(primary, (now - timedelta(minutes=1)).isoformat())
    _db(feed, (now - timedelta(days=2)).isoformat())
    monkeypatch.setattr(dashboard_data, "DATABASE_PATH", primary)
    monkeypatch.setattr(dashboard_data, "MARKET_FEED_DATABASE_PATH", feed)

    result = dashboard_data.read_market_candles(
        symbol="BTCUSDT", timeframe="1m", limit=80, database_path=primary
    )
    assert result["source"] == "primary_database"
    assert result["stale"] is False


def _ticker_db(path, price, timestamp):
    conn = sqlite3.connect(path)
    conn.execute("""
        CREATE TABLE market_ticks (
            id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, price REAL,
            price_change_24h REAL, high_24h REAL, low_24h REAL,
            volume_24h REAL, timestamp TEXT
        )
    """)
    conn.execute(
        "INSERT INTO market_ticks(symbol,price,price_change_24h,high_24h,low_24h,volume_24h,timestamp) VALUES(?,?,?,?,?,?,?)",
        ("BTCUSDT", price, 1.0, price+2, price-2, 1000, timestamp),
    )
    conn.commit()
    conn.close()


def test_market_watch_prefers_fresh_feed_ticker_over_old_primary(tmp_path, monkeypatch):
    primary = tmp_path / "primary.sqlite"
    feed = tmp_path / "feed.sqlite"
    now = datetime.now(timezone.utc)
    _ticker_db(primary, 90.0, (now-timedelta(days=1)).isoformat())
    _ticker_db(feed, 100.0, (now-timedelta(seconds=30)).isoformat())
    monkeypatch.setattr(dashboard_data, "DATABASE_PATH", primary)
    monkeypatch.setattr(dashboard_data, "MARKET_FEED_DATABASE_PATH", feed)

    result = dashboard_data.read_market_overview(primary)
    assert result["status"] == "HEALTHY"
    assert result["symbols"][0]["price"] == 100.0
    assert result["symbols"][0]["source"] == "market_feed"
