"""
Stage 6: Market data candle validation & isolation tests.
"""

from datetime import datetime, timezone

import pytest

from app.market.binance import BinanceProvider
from app.market.models import Candle
from tests.test_deferred_execution import Sides, at, make_runner


NOW = datetime(2026, 1, 1, 14, 0, tzinfo=timezone.utc)
OPEN_MS = int(datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)
CLOSE_MS = int(datetime(2026, 1, 1, 12, 59, 59, tzinfo=timezone.utc).timestamp() * 1000)


def _kline(o, h, l, c, v="10.0", open_ms=OPEN_MS, close_ms=CLOSE_MS):
    return [open_ms, str(o), str(h), str(l), str(c), str(v), close_ms]


def test_kline_to_candle_rejects_high_below_close():
    bad = _kline(100.0, 99.0, 95.0, 101.0)
    with pytest.raises(ValueError, match="inconsistent OHLC"):
        BinanceProvider._kline_to_candle("BTCUSDT", "1h", bad)


def test_kline_to_candle_rejects_low_above_open():
    bad = _kline(100.0, 105.0, 101.0, 102.0)
    with pytest.raises(ValueError, match="inconsistent OHLC"):
        BinanceProvider._kline_to_candle("BTCUSDT", "1h", bad)


def test_kline_to_candle_rejects_negative_volume():
    bad = _kline(100.0, 105.0, 95.0, 102.0, v="-1.0")
    with pytest.raises(ValueError, match="invalid volume"):
        BinanceProvider._kline_to_candle("BTCUSDT", "1h", bad)


def test_kline_to_candle_rejects_non_positive_price():
    bad = _kline(0.0, 105.0, 0.0, 102.0)
    with pytest.raises(ValueError, match="non-positive or non-finite OHLC"):
        BinanceProvider._kline_to_candle("BTCUSDT", "1h", bad)


def test_closed_candles_skips_invalid_kline_and_preserves_valid_ones():
    bad = _kline(100.0, 98.0, 95.0, 101.0)
    good = _kline(100.0, 105.0, 99.0, 103.0, v="12.5")

    candles = BinanceProvider._closed_candles_from_klines(
        "BTCUSDT", "1h", [bad, good], now=NOW
    )

    assert len(candles) == 1
    assert candles[0].close == pytest.approx(103.0)
    assert candles[0].volume == pytest.approx(12.5)


def test_symbol_isolation_invalid_kline_on_one_symbol_does_not_affect_healthy_symbol():
    bad_btc = BinanceProvider._closed_candles_from_klines(
        "BTCUSDT", "1h", [_kline(100.0, 90.0, 95.0, 101.0)], now=NOW
    )
    good_eth = BinanceProvider._closed_candles_from_klines(
        "ETHUSDT", "1h", [_kline(2000.0, 2050.0, 1980.0, 2020.0)], now=NOW
    )

    assert bad_btc == []
    assert len(good_eth) == 1
    assert good_eth[0].symbol == "ETHUSDT"


def test_runner_deferred_batch_rejects_inconsistent_ohlc():
    runner = make_runner()
    bad_candle = Candle(
        symbol="BTCUSDT",
        timeframe="1h",
        open=100.0,
        high=99.0,  # high < open/close
        low=95.0,
        close=101.0,
        volume=10.0,
        timestamp=at(0),
    )

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=[bad_candle],
        strategy=Sides("LONG"),
        timestamp=at(0),
    )

    assert result.action == "REJECT"
    assert "inconsistent latest candle OHLC range" in result.reason
