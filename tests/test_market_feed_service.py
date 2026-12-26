from datetime import datetime, timezone
import asyncio
import sqlite3

from app.market.models import Candle, Ticker
from app.market import feed_service
from app.market.feed_service import _expected_last_open, _valid_candle, MarketFeedService


def test_expected_last_open_aligns_to_closed_utc_interval():
    assert _expected_last_open("1m", 120) == 60
    assert _expected_last_open("5m", 601) == 300
    assert _expected_last_open("1h", 3601) == 0


def test_feed_validates_closed_candle_payload():
    valid = Candle("BTCUSDT", "1m", 100, 102, 99, 101, 12, datetime.now(timezone.utc))
    invalid = Candle("BTCUSDT", "1m", 100, 98, 99, 101, 12, datetime.now(timezone.utc))
    assert _valid_candle(valid, "BTCUSDT", "1m")
    assert not _valid_candle(invalid, "BTCUSDT", "1m")
    assert not _valid_candle(valid, "ETHUSDT", "1m")


def test_feed_insert_is_idempotent_and_does_not_need_primary_database():
    conn = sqlite3.connect(":memory:")
    conn.execute("""
        CREATE TABLE market_candles (
            id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, timeframe TEXT,
            open REAL, high REAL, low REAL, close REAL, volume REAL, timestamp TEXT,
            UNIQUE(symbol, timeframe, timestamp)
        )
    """)
    candle = Candle("BTCUSDT", "1m", 100, 102, 99, 101, 12, datetime.now(timezone.utc))
    assert MarketFeedService._insert(conn, [candle]) == 1
    assert MarketFeedService._insert(conn, [candle]) == 0
    assert conn.execute("SELECT COUNT(*) FROM market_candles").fetchone()[0] == 1
    conn.close()


def test_feed_retention_prunes_only_old_rows_per_symbol_timeframe(monkeypatch):
    monkeypatch.setattr(feed_service, "MAX_CANDLES_PER_PAIR", 2)
    conn = sqlite3.connect(":memory:")
    conn.execute("""
        CREATE TABLE market_candles (
            id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, timeframe TEXT,
            open REAL, high REAL, low REAL, close REAL, volume REAL, timestamp TEXT,
            UNIQUE(symbol, timeframe, timestamp)
        )
    """)
    rows = []
    for symbol in ("BTCUSDT", "ETHUSDT"):
        for i in range(4):
            stamp = datetime(2026, 1, 1, 0, i, tzinfo=timezone.utc).isoformat()
            rows.append((symbol, "1m", 100, 101, 99, 100, 10, stamp))
    conn.executemany("INSERT INTO market_candles(symbol,timeframe,open,high,low,close,volume,timestamp) VALUES(?,?,?,?,?,?,?,?)", rows)
    MarketFeedService._prune(conn)
    remaining = conn.execute("SELECT symbol, COUNT(*) FROM market_candles GROUP BY symbol ORDER BY symbol").fetchall()
    assert remaining == [("BTCUSDT", 2), ("ETHUSDT", 2)]
    conn.close()


def test_feed_covers_every_supported_dashboard_timeframe():
    from app.config.settings import SUPPORTED_TIMEFRAMES
    assert feed_service.TIMEFRAMES == tuple(SUPPORTED_TIMEFRAMES)


def test_feed_collects_and_reports_funding_history(monkeypatch):
    from app.market import derivatives, cross_exchange, funding_history

    async def derivatives_collect():
        return {"records": [{"symbol": "BTCUSDT"}], "errors": {}}
    async def cross_collect():
        return {"symbols": [{"symbol": "BTCUSDT"}], "errors": {}}
    captured = {}
    async def funding_collect(*, from_timestamp=None):
        captured["from_timestamp"] = from_timestamp
        return {"records": [{"symbol": "BTCUSDT", "timestamp": 1760000000, "funding_rate": 0.0001}], "errors": {}}

    monkeypatch.setattr(derivatives, "collect", derivatives_collect)
    monkeypatch.setattr(derivatives, "write_snapshot", lambda payload: None)
    monkeypatch.setattr(cross_exchange, "collect", cross_collect)
    monkeypatch.setattr(cross_exchange, "write_snapshot", lambda payload: None)
    monkeypatch.setattr(funding_history, "collect_funding_history", funding_collect)
    monkeypatch.setattr(funding_history, "write_funding_history", lambda payload: {"inserted": 1, "symbols_updated": 1, "total_rows": 3})
    monkeypatch.setattr(feed_service, "_earliest_funding_timestamp", lambda: 1759000000)

    service = MarketFeedService()
    result = asyncio.run(service.collect_derivatives_intelligence())
    assert result["funding_history"]["status"] == "HEALTHY"
    assert captured["from_timestamp"] == 1759000000
    assert service.snapshot()["funding_history_rows"] == 3
    assert service.snapshot()["funding_history_status"] == "HEALTHY"


def test_ticker_poll_persists_fresh_market_watch_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(feed_service, "DATA_DIR", tmp_path)
    monkeypatch.setattr(feed_service, "DB_PATH", tmp_path / "feed.sqlite")
    monkeypatch.setattr(feed_service, "SYMBOLS", ("BTCUSDT",))
    class FakeProvider:
        async def get_ticker(self, symbol):
            return Ticker(symbol, 100.0, 1.5, 105.0, 95.0, 1234.0, datetime.now(timezone.utc))
    service = MarketFeedService()
    service.providers = (("fake", FakeProvider()),)
    result = asyncio.run(service.poll_tickers_if_due())
    assert result["status"] == "HEALTHY"
    conn = sqlite3.connect(tmp_path / "feed.sqlite")
    row = conn.execute("SELECT symbol, price, price_change_24h FROM market_ticks").fetchone()
    conn.close()
    assert row == ("BTCUSDT", 100.0, 1.5)



def test_earliest_funding_timestamp_uses_oldest_one_hour_feed_candle(tmp_path, monkeypatch):
    monkeypatch.setattr(feed_service, "DB_PATH", tmp_path / "feed.sqlite")
    conn = sqlite3.connect(tmp_path / "feed.sqlite")
    conn.execute("""
        CREATE TABLE market_candles (
            id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, timeframe TEXT,
            open REAL, high REAL, low REAL, close REAL, volume REAL, timestamp TEXT
        )
    """)
    conn.executemany(
        "INSERT INTO market_candles(symbol,timeframe,timestamp) VALUES(?,?,?)",
        [
            ("BTCUSDT", "1h", "2026-11-12T00:00:00+00:00"),
            ("ETHUSDT", "1h", "2026-11-11T18:00:00+00:00"),
            ("SOLUSDT", "5m", "2026-11-01T00:00:00+00:00"),
        ],
    )
    conn.commit()
    conn.close()
    assert feed_service._earliest_funding_timestamp() == int(
        datetime(2026, 11, 11, 18, 0, tzinfo=timezone.utc).timestamp()
    )


def test_feed_default_retention_supports_extended_history():
    assert feed_service.MAX_CANDLES_PER_PAIR == 10000
