import asyncio
from datetime import datetime, timezone
from unittest import mock

import httpx
import pytest

from app.market.gateio import GateIoProvider


def _gateio_row(
    open_time_sec: int,
    *,
    open_p: float = 100.0,
    high_p: float = 105.0,
    low_p: float = 99.0,
    close_p: float = 102.0,
    base_vol: float = 42.5,
    quote_vol: float = 4335.0,
    closed_flag: str = "true",
) -> list[str]:
    return [
        str(open_time_sec),
        str(quote_vol),
        str(close_p),
        str(high_p),
        str(low_p),
        str(open_p),
        str(base_vol),
        closed_flag,
    ]


@pytest.mark.parametrize(
    "symbol,expected",
    [
        ("BTCUSDT", "BTC_USDT"),
        ("  paxgusdt ", "PAXG_USDT"),
        ("ETHBTC", "ETH_BTC"),
        ("SOL_USDT", "SOL_USDT"),
    ],
)
def test_gateio_symbol_mapping(symbol, expected):
    assert GateIoProvider._to_currency_pair(symbol) == expected


@pytest.mark.parametrize("bad_symbol", ["", "   ", "BTC", "BTC-USDT", "BTC_USDT_PERP"])
def test_gateio_invalid_symbol_raises(bad_symbol):
    with pytest.raises(ValueError):
        GateIoProvider._to_currency_pair(bad_symbol)


def test_is_candle_closed_boundary_behavior():
    # 1m candle opened at t=1000s covers [1000_000ms .. 1059_999ms]
    open_sec = 1000
    exact_last_ms = datetime.fromtimestamp(1059.999, tz=timezone.utc)
    first_next_ms = datetime.fromtimestamp(1060.000, tz=timezone.utc)

    assert GateIoProvider._is_candle_closed(open_sec, "1m", now=exact_last_ms) is False
    assert GateIoProvider._is_candle_closed(open_sec, "1m", now=first_next_ms) is True


def test_closed_candles_from_rows_drops_forming_and_preserves_order():
    now = datetime.fromtimestamp(1200.0, tz=timezone.utc)
    rows = [
        _gateio_row(1080, close_p=101.0, base_vol=10.0),  # closed (1080..1139.999)
        _gateio_row(1140, close_p=102.0, base_vol=11.0),  # closed (1140..1199.999)
        _gateio_row(1200, close_p=999.0, base_vol=99.0),  # forming (1200..1259.999)
    ]

    candles = GateIoProvider._closed_candles_from_rows("BTCUSDT", "1m", rows, now=now)
    assert len(candles) == 2
    assert [c.close for c in candles] == [101.0, 102.0]
    assert [c.volume for c in candles] == [10.0, 11.0]
    assert all(c.symbol == "BTCUSDT" for c in candles)


def test_get_candle_never_returns_forming_candle():
    now_sec = int(datetime.now(timezone.utc).timestamp())
    current_minute_open = now_sec - (now_sec % 60)
    prev_minute_open = current_minute_open - 60

    rows = [
        _gateio_row(prev_minute_open, open_p=250.0, high_p=252.0, low_p=249.0, close_p=250.5),
        _gateio_row(current_minute_open, open_p=999.0, high_p=1001.0, low_p=998.0, close_p=999.9),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v4/spot/candlesticks"
        assert request.url.params["currency_pair"] == "PAXG_USDT"
        assert request.url.params["interval"] == "1m"
        return httpx.Response(200, json=rows)

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def fake_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    provider = GateIoProvider()
    with mock.patch("app.market.gateio.httpx.AsyncClient", fake_async_client):
        candle = asyncio.run(provider.get_candle("PAXGUSDT", "1m"))

    assert candle.symbol == "PAXGUSDT"
    assert candle.close == 250.5


def test_get_candle_raises_when_only_forming_candle_present():
    now_sec = int(datetime.now(timezone.utc).timestamp())
    current_minute_open = now_sec - (now_sec % 60)
    rows = [_gateio_row(current_minute_open, close_p=999.9)]

    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=rows))
    real_async_client = httpx.AsyncClient

    def fake_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    provider = GateIoProvider()
    with mock.patch("app.market.gateio.httpx.AsyncClient", fake_async_client):
        with pytest.raises(ValueError, match="still forming"):
            asyncio.run(provider.get_candle("BTCUSDT", "1m"))


def test_get_historical_candles_drops_trailing_forming_and_respects_limit():
    now_sec = int(datetime.now(timezone.utc).timestamp())
    current_hour_open = now_sec - (now_sec % 3600)

    rows = [
        _gateio_row(current_hour_open - 4 * 3600, close_p=100.0),
        _gateio_row(current_hour_open - 3 * 3600, close_p=101.0),
        _gateio_row(current_hour_open - 2 * 3600, close_p=102.0),
        _gateio_row(current_hour_open - 1 * 3600, close_p=103.0),
        _gateio_row(current_hour_open, close_p=999.0),
    ]

    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=rows))
    real_async_client = httpx.AsyncClient

    def fake_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    provider = GateIoProvider()
    with mock.patch("app.market.gateio.httpx.AsyncClient", fake_async_client):
        candles = asyncio.run(provider.get_historical_candles("BTCUSDT", "1h", limit=3))

    assert len(candles) == 3
    assert [c.close for c in candles] == [101.0, 102.0, 103.0]


def test_get_ticker_parses_gateio_response():
    payload = [
        {
            "currency_pair": "BTC_USDT",
            "last": "94500.25",
            "change_percentage": "1.75",
            "high_24h": "95200.0",
            "low_24h": "92100.0",
            "base_volume": "8123.4",
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v4/spot/tickers"
        assert request.url.params["currency_pair"] == "BTC_USDT"
        return httpx.Response(200, json=payload)

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def fake_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    provider = GateIoProvider()
    with mock.patch("app.market.gateio.httpx.AsyncClient", fake_async_client):
        ticker = asyncio.run(provider.get_ticker("BTCUSDT"))

    assert ticker.symbol == "BTCUSDT"
    assert ticker.price == 94500.25
    assert ticker.price_change_24h == 1.75
    assert ticker.high_24h == 95200.0
    assert ticker.low_24h == 92100.0
    assert ticker.volume_24h == 8123.4


def test_gateio_provider_reads_settings_and_validates_explicit_url(monkeypatch):
    import app.market.gateio as gateio_module

    default_provider = GateIoProvider()
    assert default_provider.base_url == "https://api.gateio.ws"

    monkeypatch.setattr(gateio_module.settings, "gateio_base_url", "https://custom.gateio.test")
    configured_provider = GateIoProvider()
    assert configured_provider.base_url == "https://custom.gateio.test"

    with pytest.raises(ValueError):
        GateIoProvider(base_url="invalid-url")


def test_row_to_candle_rejects_inconsistent_ohlc_bounds():
    bad_row = _gateio_row(1000, open_p=100.0, high_p=105.0, low_p=99.0, close_p=250.5)
    with pytest.raises(ValueError, match="Inconsistent OHLC bounds"):
        GateIoProvider._row_to_candle("BTCUSDT", "1m", bad_row)


def test_main_wires_gateio_provider_when_configured(monkeypatch):
    import app.main as main_module

    monkeypatch.setattr(main_module.settings, "market_data_provider", "gateio")
    monkeypatch.setattr(main_module.settings, "defer_execution", False)
    monkeypatch.setattr(main_module, "initialize_database", lambda: None)
    monkeypatch.setattr(main_module, "initialize_candle_database", lambda: None)
    monkeypatch.setattr(main_module, "initialize_position_database", lambda: None)
    monkeypatch.setattr(main_module, "initialize_pending_intents_database", lambda: None)
    monkeypatch.setattr(main_module, "create_paper_trading_engine", lambda **kwargs: mock.MagicMock())

    captured = {}

    class DummyWarmup:
        def __init__(self, provider, symbols, limit, timeframe="1m"):
            captured["warmup_provider"] = provider

        async def warmup(self):
            return {"BTCUSDT": 0}

    class DummyCollector:
        def __init__(self, provider, symbols, interval_seconds, timeframe="1m"):
            captured["collector_provider"] = provider

    class DummyOrchestrator:
        def __init__(self, collector, trading_service, strategies, interval_seconds):
            pass

        async def run(self):
            return None

    monkeypatch.setattr(main_module, "MarketWarmup", DummyWarmup)
    monkeypatch.setattr(main_module, "MarketCollector", DummyCollector)
    monkeypatch.setattr(main_module, "TradingOrchestrator", DummyOrchestrator)

    asyncio.run(main_module.main())

    assert isinstance(captured["warmup_provider"], GateIoProvider)
    assert isinstance(captured["collector_provider"], GateIoProvider)


def test_providers_and_main_fallback_when_settings_is_minimal_namespace(monkeypatch):
    from types import SimpleNamespace
    import app.main as main_module
    import app.market.binance as binance_module
    import app.market.gateio as gateio_module
    from app.market.binance import BinanceProvider

    minimal_settings = SimpleNamespace(
        environment="test",
        symbols=["BTCUSDT"],
        market_poll_interval_seconds=60,
        defer_execution=False,
    )

    monkeypatch.setattr(binance_module, "settings", minimal_settings)
    monkeypatch.setattr(gateio_module, "settings", minimal_settings)
    monkeypatch.setattr(main_module, "settings", minimal_settings)

    assert BinanceProvider().base_url == "https://api.binance.us"
    assert GateIoProvider().base_url == "https://api.gateio.ws"

    monkeypatch.setattr(main_module, "initialize_database", lambda: None)
    monkeypatch.setattr(main_module, "initialize_candle_database", lambda: None)
    monkeypatch.setattr(main_module, "initialize_position_database", lambda: None)
    monkeypatch.setattr(main_module, "initialize_pending_intents_database", lambda: None)
    monkeypatch.setattr(main_module, "create_paper_trading_engine", lambda **kwargs: mock.MagicMock())

    captured = {}

    class DummyWarmup:
        def __init__(self, provider, symbols, limit, timeframe="1m"):
            captured["warmup_provider"] = provider

        async def warmup(self):
            return {"BTCUSDT": 0}

    class DummyCollector:
        def __init__(self, provider, symbols, interval_seconds, timeframe="1m"):
            captured["collector_provider"] = provider

    class DummyOrchestrator:
        def __init__(self, collector, trading_service, strategies, interval_seconds):
            pass

        async def run(self):
            return None

    monkeypatch.setattr(main_module, "MarketWarmup", DummyWarmup)
    monkeypatch.setattr(main_module, "MarketCollector", DummyCollector)
    monkeypatch.setattr(main_module, "TradingOrchestrator", DummyOrchestrator)

    asyncio.run(main_module.main())

    assert isinstance(captured["warmup_provider"], BinanceProvider)
    assert isinstance(captured["collector_provider"], BinanceProvider)
