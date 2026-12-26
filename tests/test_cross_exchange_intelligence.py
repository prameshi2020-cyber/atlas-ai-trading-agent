import json
import threading
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from urllib.request import urlopen

from app.dashboard_cross_exchange import read_cross_exchange
from app.dashboard_server import build_handler


def fixture():
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "provider": "test venues",
        "mode": "read_only",
        "symbols": [{
            "symbol": "BTCUSDT", "exchange_count": 2,
            "median_reference_price": 50000.0,
            "max_price_deviation_bps": 2.0,
            "funding_min": -0.0001, "funding_max": 0.0002,
            "oi_reported_usd_sum": 1000000.0, "oi_reporting_venues": 2,
            "venues": [
                {"exchange": "Binance", "last_price": 50000.0, "mark_price": 50001.0,
                 "funding_rate": 0.0001, "open_interest_usd": 600000.0, "volume_24h_usd": 10000000.0},
                {"exchange": "Bybit", "last_price": 49999.0, "mark_price": 50000.0,
                 "funding_rate": -0.0001, "open_interest_usd": 400000.0, "volume_24h_usd": 8000000.0},
            ],
        }],
        "errors": {},
    }


def test_cross_exchange_loader_waiting_stale_and_healthy(tmp_path):
    missing = read_cross_exchange(tmp_path / "missing.json")
    assert missing["status"] == "WAITING"

    path = tmp_path / "cross.json"
    payload = fixture()
    path.write_text(json.dumps(payload), encoding="utf-8")
    result = read_cross_exchange(path)
    assert result["status"] == "PARTIAL"
    assert result["available"] is True
    assert result["symbols"][0]["exchange_count"] == 2

    payload["generated_at"] = "2020-01-01T00:00:00+00:00"
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert read_cross_exchange(path)["status"] == "STALE"

    payload["generated_at"] = (datetime.now(timezone.utc) + __import__("datetime").timedelta(minutes=10)).isoformat()
    path.write_text(json.dumps(payload), encoding="utf-8")
    future = read_cross_exchange(path)
    assert future["status"] == "STALE"
    assert any("future-dated" in warning for warning in future["warnings"])


def test_cross_exchange_dashboard_endpoint_is_read_only(tmp_path):
    snapshot = tmp_path / "cross.json"
    snapshot.write_text(json.dumps(fixture()), encoding="utf-8")
    index = tmp_path / "index.html"
    index.write_text("<html>test</html>", encoding="utf-8")
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        build_handler(
            status_path=tmp_path / "status.json",
            index_path=index,
            database_path=tmp_path / "empty.sqlite",
            derivatives_path=tmp_path / "derivatives.json",
            cross_exchange_path=snapshot,
        ),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urlopen(f"http://127.0.0.1:{server.server_port}/api/cross-exchange") as response:
            result = json.loads(response.read().decode("utf-8"))
        assert result["available"] is True
        assert result["mode"] == "read_only"
        assert result["symbols"][0]["symbol"] == "BTCUSDT"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
