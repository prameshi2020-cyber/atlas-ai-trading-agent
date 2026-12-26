from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from app.market.collector import MarketCollector
from app.market.models import Candle, Ticker


STAMP = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)


def ticker(symbol: str) -> Ticker:
    return Ticker(
        symbol=symbol,
        price=100.0,
        price_change_24h=1.0,
        high_24h=101.0,
        low_24h=99.0,
        volume_24h=1000.0,
        timestamp=STAMP,
    )


def candle(symbol: str, timeframe: str = "1m") -> Candle:
    return Candle(
        symbol=symbol,
        timeframe=timeframe,
        open=100.0,
        high=102.0,
        low=99.0,
        close=101.0,
        volume=1000.0,
        timestamp=STAMP,
    )


class DetailedProvider:
    def __init__(self):
        self.ticker_records = [ticker("BTCUSDT"), ticker("ETHUSDT")]
        self.candle_records = [candle("BTCUSDT"), candle("ETHUSDT")]
        self.ticker_errors = {}
        self.candle_errors = {}

    async def get_tickers_detailed(self, symbols):
        return self.ticker_records, self.ticker_errors

    async def get_candles_detailed(self, symbols, timeframe="1m"):
        return self.candle_records, self.candle_errors


def build_collector(provider, symbols=None):
    return MarketCollector(
        provider=provider,
        symbols=symbols or ["BTCUSDT", "ETHUSDT"],
    )


def test_base_provider_detailed_fetch_keeps_per_symbol_errors():
    from app.market.base import MarketDataProvider

    class Provider(MarketDataProvider):
        async def get_ticker(self, symbol):
            if symbol == "ETHUSDT":
                raise ConnectionError("exchange refused connection")
            return ticker(symbol)

        async def get_candle(self, symbol, timeframe="1m"):
            if symbol == "ETHUSDT":
                raise TimeoutError("candle request timed out")
            return candle(symbol, timeframe)

    provider = Provider()
    tickers, ticker_errors = asyncio.run(
        provider.get_tickers_detailed(["BTCUSDT", "ETHUSDT"])
    )
    candles, candle_errors = asyncio.run(
        provider.get_candles_detailed(["BTCUSDT", "ETHUSDT"], "1m")
    )

    assert [item.symbol for item in tickers] == ["BTCUSDT"]
    assert ticker_errors["ETHUSDT"].startswith("ConnectionError")
    assert [item.symbol for item in candles] == ["BTCUSDT"]
    assert candle_errors["ETHUSDT"].startswith("TimeoutError")


def test_batch_only_provider_overrides_remain_supported():
    from app.market.base import MarketDataProvider

    class BatchOnlyProvider(MarketDataProvider):
        async def get_ticker(self, symbol):
            return ticker(symbol)

        async def get_tickers(self, symbols):
            return [ticker(symbol) for symbol in symbols]

        async def get_candles(self, symbols, timeframe="1m"):
            return [candle(symbol, timeframe) for symbol in symbols]

    provider = BatchOnlyProvider()
    tickers, ticker_errors = asyncio.run(
        provider.get_tickers_detailed(["BTCUSDT", "ETHUSDT"])
    )
    candles, candle_errors = asyncio.run(
        provider.get_candles_detailed(["BTCUSDT", "ETHUSDT"], "1m")
    )

    assert [item.symbol for item in tickers] == ["BTCUSDT", "ETHUSDT"]
    assert ticker_errors == {}
    assert [item.symbol for item in candles] == ["BTCUSDT", "ETHUSDT"]
    assert candle_errors == {}


def test_fetch_error_text_redacts_credential_like_query_values():
    from app.market.base import _describe_error

    error = _describe_error(
        RuntimeError("request failed https://example.test/data?api_key=secret123&token=abc")
    )

    assert "secret123" not in error
    assert "token=abc" not in error
    assert "[REDACTED]" in error


@pytest.mark.parametrize(
    "provider_name",
    ["binance", "gateio"],
)
def test_exchange_providers_preserve_per_symbol_candle_errors(monkeypatch, provider_name):
    if provider_name == "binance":
        from app.market.binance import BinanceProvider as Provider
    else:
        from app.market.gateio import GateIoProvider as Provider

    provider = Provider()

    async def fake_get_candle(symbol, timeframe="1m"):
        if symbol == "ETHUSDT":
            raise ConnectionError("exchange connection refused")
        return candle(symbol, timeframe)

    monkeypatch.setattr(provider, "get_candle", fake_get_candle)
    records, errors = asyncio.run(
        provider.get_candles_detailed(["BTCUSDT", "ETHUSDT"], "1m")
    )

    assert [record.symbol for record in records] == ["BTCUSDT"]
    assert errors["ETHUSDT"].startswith("ConnectionError")


def test_detailed_provider_error_strings_are_sanitized(monkeypatch):
    provider = DetailedProvider()
    provider.ticker_records = [ticker("BTCUSDT")]
    provider.candle_records = [candle("BTCUSDT")]
    provider.ticker_errors = {"ETHUSDT": "HTTPError: api_key=secret-value&token=secret-token"}
    provider.candle_errors = {"ETHUSDT": "ReadTimeout: password=hunter2"}
    monkeypatch.setattr("app.market.collector.save_ticker", lambda _: None)
    monkeypatch.setattr("app.market.collector.save_candle", lambda _: None)

    report = asyncio.run(build_collector(provider).collect_once())
    text = str(report.to_dict())

    assert "secret-value" not in text
    assert "secret-token" not in text
    assert "hunter2" not in text
    assert "[REDACTED]" in text


def test_report_is_healthy_when_every_symbol_is_fetched_and_saved(monkeypatch):
    provider = DetailedProvider()
    saved_tickers = []
    saved_candles = []
    monkeypatch.setattr("app.market.collector.save_ticker", saved_tickers.append)
    monkeypatch.setattr("app.market.collector.save_candle", saved_candles.append)

    report = asyncio.run(build_collector(provider).collect_once())

    assert report.healthy is True
    assert report.status == "HEALTHY"
    assert report.tickers.saved_symbols == ("BTCUSDT", "ETHUSDT")
    assert report.candles.saved_symbols == ("BTCUSDT", "ETHUSDT")
    assert len(saved_tickers) == 2
    assert len(saved_candles) == 2
    import json
    json.dumps(report.to_dict(), allow_nan=False)


def test_report_preserves_per_symbol_fetch_failures_and_missing_symbols(monkeypatch):
    provider = DetailedProvider()
    provider.ticker_records = [ticker("BTCUSDT")]
    provider.candle_records = [candle("BTCUSDT")]
    provider.ticker_errors = {"ETHUSDT": "ConnectError: connection refused"}
    provider.candle_errors = {"ETHUSDT": "ReadTimeout: request timed out"}
    monkeypatch.setattr("app.market.collector.save_ticker", lambda _: None)
    monkeypatch.setattr("app.market.collector.save_candle", lambda _: None)

    report = asyncio.run(build_collector(provider).collect_once())

    assert report.healthy is False
    assert report.status == "PARTIAL"
    assert report.tickers.missing_symbols == ("ETHUSDT",)
    assert report.candles.missing_symbols == ("ETHUSDT",)
    assert report.tickers.fetch_errors["ETHUSDT"].startswith("ConnectError")
    assert report.candles.fetch_errors["ETHUSDT"].startswith("ReadTimeout")
    assert report.to_dict()["candles"]["missing_symbols"] == ["ETHUSDT"]


def test_report_captures_provider_level_failure_without_raising(monkeypatch):
    class BrokenProvider:
        async def get_tickers(self, symbols):
            raise RuntimeError("exchange unavailable")

        async def get_candles(self, symbols, timeframe="1m"):
            raise RuntimeError("exchange unavailable")

    monkeypatch.setattr("app.market.collector.save_ticker", lambda _: None)
    monkeypatch.setattr("app.market.collector.save_candle", lambda _: None)

    report = asyncio.run(build_collector(BrokenProvider()).collect_once())

    assert report.status == "FAILED"
    assert report.tickers.provider_error.startswith("RuntimeError")
    assert report.candles.provider_error.startswith("RuntimeError")
    assert report.tickers.missing_symbols == ("BTCUSDT", "ETHUSDT")
    assert report.candles.missing_symbols == ("BTCUSDT", "ETHUSDT")
    assert report.tickers.fetch_errors == {}
    assert report.candles.fetch_errors == {}


def test_report_captures_persistence_failures_per_symbol(monkeypatch):
    provider = DetailedProvider()

    def save_ticker_record(record):
        if record.symbol == "ETHUSDT":
            raise OSError("disk unavailable")

    monkeypatch.setattr("app.market.collector.save_ticker", save_ticker_record)
    monkeypatch.setattr("app.market.collector.save_candle", lambda _: None)

    report = asyncio.run(build_collector(provider).collect_once())

    assert report.healthy is False
    assert report.tickers.save_errors["ETHUSDT"].startswith("OSError")
    assert report.tickers.saved_symbols == ("BTCUSDT",)
    assert report.tickers.missing_symbols == ()


def test_report_rejects_unexpected_and_duplicate_symbols(monkeypatch):
    provider = DetailedProvider()
    provider.ticker_records = [
        ticker("BTCUSDT"),
        ticker("BTCUSDT"),
        ticker("SOLUSDT"),
    ]
    provider.candle_records = [candle("BTCUSDT"), candle("ETHUSDT")]
    saved = []
    monkeypatch.setattr("app.market.collector.save_ticker", saved.append)
    monkeypatch.setattr("app.market.collector.save_candle", lambda _: None)

    report = asyncio.run(build_collector(provider).collect_once())

    assert report.tickers.duplicate_symbols == ("BTCUSDT",)
    assert report.tickers.unexpected_symbols == ("SOLUSDT",)
    assert [item.symbol for item in saved] == ["BTCUSDT"]


def test_collector_validates_candle_timeframe_and_symbol_configuration(monkeypatch):
    provider = DetailedProvider()
    provider.candle_records = [candle("BTCUSDT", "5m")]
    monkeypatch.setattr("app.market.collector.save_ticker", lambda _: None)
    monkeypatch.setattr("app.market.collector.save_candle", lambda _: None)

    report = asyncio.run(build_collector(provider).collect_once())

    assert report.candles.save_errors == {}
    assert "BTCUSDT" in report.candles.fetch_errors
    assert report.candles.saved_symbols == ()

    with pytest.raises(ValueError, match="symbols must be unique"):
        build_collector(provider, ["BTCUSDT", "btcusdt"])


def test_collector_propagates_cancellation():
    class CancelledProvider:
        async def get_tickers_detailed(self, symbols):
            raise asyncio.CancelledError

    collector = build_collector(CancelledProvider())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(collector.collect_once())


def test_legacy_provider_is_supported_and_missing_symbols_are_visible(monkeypatch):
    class LegacyProvider:
        async def get_tickers(self, symbols):
            return [ticker("BTCUSDT")]

        async def get_candles(self, symbols, timeframe="1m"):
            return [candle("BTCUSDT", timeframe)]

    monkeypatch.setattr("app.market.collector.save_ticker", lambda _: None)
    monkeypatch.setattr("app.market.collector.save_candle", lambda _: None)

    report = asyncio.run(build_collector(LegacyProvider()).collect_once())

    assert report.tickers.missing_symbols == ("ETHUSDT",)
    assert report.candles.missing_symbols == ("ETHUSDT",)
    assert report.tickers.fetch_errors["ETHUSDT"] == "provider returned no record for this symbol"
