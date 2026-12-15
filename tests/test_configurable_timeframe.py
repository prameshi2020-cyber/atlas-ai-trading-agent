"""Configurable candle timeframe (TIMEFRAME, default "1m") end-to-end tests.

Everything runs against the isolated per-test database from conftest
(``tmp_path``); no network provider is contacted — warmup/collection
use in-memory fakes that record the timeframe they were asked for.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.config.settings import (
    DEFAULT_TIMEFRAME,
    SUPPORTED_TIMEFRAMES,
    parse_timeframe,
)
from app.database.models import load_candles, save_candles
from app.market.collector import MarketCollector
from app.market.models import Candle
from app.market.warmup import MarketWarmup
from app.strategy.stop_policy import StopPolicy
from app.trading import intent_manager
from app.trading.bootstrap import create_paper_trading_engine
from app.trading.market_service import MarketTradingService
from app.trading.runner import PaperTradingRunner, RunnerResult

S = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def make_candle(timestamp, timeframe="5m", *, open_=100.0, high=102.0, low=99.0, close=101.0):
    return Candle(
        symbol="BTCUSDT",
        timeframe=timeframe,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=10.0,
        timestamp=timestamp,
    )


class FakeWarmupProvider:
    def __init__(self):
        self.calls = []

    async def get_historical_candles(self, symbol, timeframe="1m", limit=100):
        self.calls.append(
            {"symbol": symbol, "timeframe": timeframe, "limit": limit}
        )
        step = timedelta(minutes=5) if timeframe == "5m" else timedelta(minutes=1)
        return [
            make_candle(S + i * step, timeframe=timeframe) for i in range(3)
        ]


class FakeCollectorProvider:
    def __init__(self):
        self.ticker_calls = []
        self.candle_calls = []

    async def get_tickers(self, symbols):
        self.ticker_calls.append(list(symbols))
        return []

    async def get_candles(self, symbols, timeframe="1m"):
        self.candle_calls.append(
            {"symbols": list(symbols), "timeframe": timeframe}
        )
        return [make_candle(S, timeframe=timeframe)]


class ScriptedStrategy:
    """Returns a scripted side per call (mirrors tests.test_deferred_execution.Sides)."""

    def __init__(self, *sides, atr=2.0):
        self.sides = list(sides)
        self.atr = atr
        self.calls = 0

    def generate_signal(self, *, symbol, candles):
        side = self.sides[min(self.calls, len(self.sides) - 1)]
        self.calls += 1
        return SimpleNamespace(
            symbol=symbol,
            side=side,
            price=candles[-1].close,
            timestamp=candles[-1].timestamp,
            atr=None if side == "FLAT" else self.atr,
        )


class RecordingCoordinator:
    def __init__(self):
        self.calls = []

    def process_candles(self, *, symbol, candles, strategy, timestamp):
        self.calls.append(
            {
                "symbol": symbol,
                "candles": candles,
                "strategy": strategy,
                "timestamp": timestamp,
            }
        )
        return RunnerResult(action="HOLD", execution=None, reason="test")


# --- parse_timeframe -------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [(tf, tf) for tf in SUPPORTED_TIMEFRAMES] + [(" 5M ", "5m"), (" 1H ", "1h")],
)
def test_parse_timeframe_accepts_supported_values(raw, expected):
    assert DEFAULT_TIMEFRAME == "1m"
    assert parse_timeframe(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [None, 5, 5.0, ["5m"], "", "   ", "2m", "3m", "60m", "1w", "60s", "5min", "abc"],
)
def test_parse_timeframe_rejects_invalid_values(raw):
    with pytest.raises(ValueError):
        parse_timeframe(raw)


# --- warmup ----------------------------------------------------------------


def test_warmup_fetches_and_persists_5m_candles():
    provider = FakeWarmupProvider()
    warmup = MarketWarmup(
        provider=provider,
        symbols=["BTCUSDT"],
        limit=3,
        timeframe=" 5M ",
    )
    assert warmup.timeframe == "5m"

    result = asyncio.run(warmup.warmup())

    assert result == {"BTCUSDT": 3}
    assert provider.calls == [
        {"symbol": "BTCUSDT", "timeframe": "5m", "limit": 3}
    ]

    loaded = load_candles("BTCUSDT", "5m")
    assert [c.timestamp for c in loaded] == [
        S,
        S + timedelta(minutes=5),
        S + timedelta(minutes=10),
    ]
    assert all(c.timeframe == "5m" for c in loaded)
    assert load_candles("BTCUSDT", "1m") == []


# --- collector -------------------------------------------------------------


def test_collector_requests_and_saves_5m_candles(caplog):
    provider = FakeCollectorProvider()
    collector = MarketCollector(
        provider=provider,
        symbols=["BTCUSDT"],
        timeframe="5m",
    )
    assert collector.timeframe == "5m"

    with caplog.at_level(logging.INFO, logger="app.market.collector"):
        asyncio.run(collector.collect_once())

    assert provider.candle_calls == [
        {"symbols": ["BTCUSDT"], "timeframe": "5m"}
    ]
    loaded = load_candles("BTCUSDT", "5m")
    assert len(loaded) == 1
    assert loaded[0].timeframe == "5m"
    assert "BTCUSDT 5m candle" in caplog.text


# --- market trading service --------------------------------------------------


def test_market_service_loads_5m_candles_from_database():
    save_candles(
        [
            make_candle(S, "5m", close=100.0),
            make_candle(S + timedelta(minutes=5), "5m", close=101.0),
            # Decoy 1m candle must not leak into the 5m service.
            make_candle(S, "1m", close=999.0),
        ]
    )

    coordinator = RecordingCoordinator()
    service = MarketTradingService(coordinator=coordinator, timeframe="5m")
    assert service.timeframe == "5m"

    result = service.process_symbol(
        symbol="BTCUSDT",
        strategy=object(),
        timestamp=S + timedelta(minutes=10),
    )

    assert result.action == "HOLD"
    assert len(coordinator.calls) == 1
    candles = coordinator.calls[0]["candles"]
    assert len(candles) == 2
    assert all(c.timeframe == "5m" for c in candles)


# --- bootstrap mark valuation ------------------------------------------------


def test_create_paper_trading_engine_5m_mark_valuation():
    save_candles(
        [
            make_candle(S, "5m", open_=100.0, high=115.0, low=99.0, close=110.0),
            make_candle(
                S + timedelta(minutes=5), "5m",
                open_=110.0, high=125.0, low=109.0, close=120.0,
            ),
            # Decoy: a same-instant 1m candle must be ignored by a 5m provider.
            make_candle(S + timedelta(minutes=4), "1m", close=999.0),
        ]
    )

    engine = create_paper_trading_engine(initial_cash=10_000.0, timeframe="5m")

    assert engine.mark_price_provider.timeframe == "5m"
    assert engine.max_mark_age == timedelta(minutes=5)

    # The S candle closes at S+5m; before that it is not yet knowable.
    assert (
        engine.mark_price_provider.get_mark_quote(
            "BTCUSDT", evaluation_time=S + timedelta(minutes=4)
        )
        is None
    )

    quote = engine.mark_price_provider.get_mark_quote(
        "BTCUSDT", evaluation_time=S + timedelta(minutes=5)
    )
    assert quote is not None
    assert quote.price == pytest.approx(110.0)
    assert quote.timestamp == S + timedelta(minutes=5)

    quote = engine.mark_price_provider.get_mark_quote(
        "BTCUSDT", evaluation_time=S + timedelta(minutes=10)
    )
    assert quote is not None
    assert quote.price == pytest.approx(120.0)
    assert quote.timestamp == S + timedelta(minutes=10)


def test_create_paper_trading_engine_defaults_to_1m():
    engine = create_paper_trading_engine(initial_cash=10_000.0)

    assert engine.mark_price_provider.timeframe == "1m"
    assert engine.max_mark_age == timedelta(minutes=1)


# --- deferred runner on S + 5m -----------------------------------------------


def _bar(minute_offset, o, h, l, c):
    return {
        "open": o,
        "high": h,
        "low": l,
        "close": c,
        "timeframe": "5m",
        "timestamp": S + timedelta(minutes=minute_offset),
    }


def test_deferred_runner_executes_intent_on_s_plus_5m():
    b0 = _bar(0, 100.0, 101.0, 99.0, 100.0)
    b1 = _bar(5, 100.0, 102.0, 99.5, 101.0)

    # Persist the 5m candles so the bootstrap engine's 5m mark provider
    # can value the portfolio at execution time (S+5m sees b0's close).
    save_candles(
        [
            make_candle(S, "5m", open_=100.0, high=101.0, low=99.0, close=100.0),
            make_candle(
                S + timedelta(minutes=5), "5m",
                open_=100.0, high=102.0, low=99.5, close=101.0,
            ),
        ]
    )

    engine = create_paper_trading_engine(initial_cash=10_000.0, timeframe="5m")
    runner = PaperTradingRunner(
        execution_engine=engine,
        stop_policy=StopPolicy(atr_multiplier=1.5),
        defer_execution=True,
    )
    strategy = ScriptedStrategy("LONG")

    # Signal on closed candle S persists a PENDING intent; it must wait
    # while the successor (S+5m) has not arrived.
    r0 = runner.process_candles(
        symbol="BTCUSDT", candles=[b0], strategy=strategy, timestamp=S
    )
    assert r0.action == "PERSISTED_INTENT"

    r_wait = runner.process_candles(
        symbol="BTCUSDT",
        candles=[b0],
        strategy=strategy,
        timestamp=S + timedelta(minutes=2),
    )
    assert r_wait.action == "HOLD"
    pending = intent_manager.load_pending_intents(status="PENDING")
    assert len(pending) == 1
    assert engine.position_manager.get_position("BTCUSDT") is None

    # The immediate successor arrives: execute at its OPEN (S+5m).
    r1 = runner.process_candles(
        symbol="BTCUSDT",
        candles=[b0, b1],
        strategy=strategy,
        timestamp=S + timedelta(minutes=5),
    )
    assert r1.action == "INTENT_EXECUTED"

    position = engine.position_manager.get_position("BTCUSDT")
    assert position is not None
    assert position.side == "LONG"
    assert position.entry_price == pytest.approx(100.0)  # b1 open
    assert position.entry_time == S + timedelta(minutes=5)
    assert (
        intent_manager.get_intent(pending[0].intent_id).status == "EXECUTED"
    )


# --- invalid timeframes across components ------------------------------------


def test_invalid_timeframes_rejected_across_components():
    coordinator = RecordingCoordinator()

    with pytest.raises(ValueError):
        MarketWarmup(
            provider=FakeWarmupProvider(),
            symbols=["BTCUSDT"],
            timeframe="3m",
        )
    with pytest.raises(ValueError):
        MarketCollector(
            provider=FakeCollectorProvider(),
            symbols=["BTCUSDT"],
            timeframe=5,
        )
    with pytest.raises(ValueError):
        MarketTradingService(coordinator=coordinator, timeframe="")
    with pytest.raises(ValueError):
        create_paper_trading_engine(initial_cash=10_000.0, timeframe=None)

    # Defaults stay "1m" everywhere when timeframe is not supplied.
    assert (
        MarketWarmup(provider=FakeWarmupProvider(), symbols=["BTCUSDT"]).timeframe
        == "1m"
    )
    assert (
        MarketCollector(
            provider=FakeCollectorProvider(), symbols=["BTCUSDT"]
        ).timeframe
        == "1m"
    )
    assert MarketTradingService(coordinator=coordinator).timeframe == "1m"
