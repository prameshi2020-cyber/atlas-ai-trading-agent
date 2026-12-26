import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import urlopen

from app.dashboard_server import build_handler


def _make_db(path):
    connection = sqlite3.connect(path)
    connection.execute("""
        CREATE TABLE market_candles (
            id INTEGER PRIMARY KEY, symbol TEXT, timeframe TEXT,
            open REAL, high REAL, low REAL, close REAL, volume REAL, timestamp TEXT
        )
    """)
    now = datetime.now(timezone.utc)
    rows = []
    for index in range(100):
        close = 100 + index * 0.2
        stamp = (now - timedelta(hours=100-index)).isoformat()
        rows.append((index + 1, "BTCUSDT", "1h", close-0.1, close+0.5, close-0.5, close, 1000, stamp))
    connection.executemany("INSERT INTO market_candles VALUES (?,?,?,?,?,?,?,?,?)", rows)
    connection.commit()
    connection.close()


def test_market_regime_endpoint_returns_read_only_explainable_result(tmp_path):
    database = tmp_path / "atlas.sqlite"
    _make_db(database)
    index = tmp_path / "index.html"
    index.write_text("<html>test</html>", encoding="utf-8")
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        build_handler(
            status_path=tmp_path / "status.json",
            index_path=index,
            database_path=database,
            derivatives_path=tmp_path / "no-derivatives.json",
            cross_exchange_path=tmp_path / "no-cross.json",
        ),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        with urlopen(base + "/api/market-regime?symbol=BTCUSDT&timeframe=1h") as response:
            result = json.loads(response.read().decode("utf-8"))
        assert response.status == 200
        assert result["available"] is True
        assert result["symbol"] == "BTCUSDT"
        assert result["trend"] == "BULLISH"
        assert result["mode"] == "read_only"
        assert result["trade_instruction"] is None
        assert result["reasons"]
        assert result["derivatives_source_status"] == "WAITING"
        assert result["cross_exchange_source_status"] == "WAITING"
        assert any("Derivatives source status is WAITING" in item for item in result["warnings"])

        try:
            urlopen(base + "/api/market-regime?symbol=BTC%2FUSDT&timeframe=1h")
        except HTTPError as error:
            assert error.code == 400
        else:
            raise AssertionError("invalid symbol was accepted")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
