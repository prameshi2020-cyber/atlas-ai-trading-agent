import asyncio
from datetime import datetime, timezone

import pytest

from app.trading.runner import RunnerResult


TIMESTAMP = datetime(
    2026,
    9,
    2,
    20,
    0,
    0,
    tzinfo=timezone.utc,
)


class FakeCollector:
    def __init__(self):
        self.calls = 0
        self.events = []

    async def collect_once(self):
        self.calls += 1
        self.events.append("collect")


class FakeTradingService:
    def __init__(self, results=None, errors=None, events=None):
        self.calls = []
        self.results = results or {}
        self.errors = errors or {}
        self.events = events if events is not None else []

    def process_symbol(
        self,
        *,
        symbol,
        strategy,
        timestamp,
    ):
        self.calls.append(
            {
                "symbol": symbol,
                "strategy": strategy,
                "timestamp": timestamp,
            }
        )

        self.events.append(f"trade:{symbol}")

        if symbol in self.errors:
            raise self.errors[symbol]

        return self.results.get(
            symbol,
            RunnerResult(
                action="HOLD",
                execution=None,
                reason="test",
            ),
        )


def test_orchestrator_retains_and_passes_market_collection_report(monkeypatch, caplog):
    import app.trading.orchestrator as orchestrator_module

    class CollectionReport:
        healthy = False
        status = "PARTIAL"

        def to_dict(self):
            return {"status": self.status, "healthy": self.healthy}

        def format_summary(self):
            return "Market collection PARTIAL"

    collection = CollectionReport()

    class ReportingCollector:
        async def collect_once(self):
            return collection

    captured = {}

    def fake_health_report(engine, **kwargs):
        captured.update(kwargs)
        return type(
            "Report",
            (),
            {
                "healthy": False,
                "issues": ["market data incomplete"],
                "cash": 1000.0,
                "spendable_cash": 1000.0,
                "portfolio_equity": 1000.0,
                "current_drawdown_pct": 0.0,
                "halted": False,
                "open_position_count": 0,
                "max_concurrent_positions": 3,
                "market_data": {"status": "PARTIAL"},
            },
        )()

    monkeypatch.setattr(
        orchestrator_module,
        "build_operator_health_report",
        fake_health_report,
    )

    orchestrator = orchestrator_module.TradingOrchestrator(
        collector=ReportingCollector(),
        trading_service=FakeTradingService(),
        strategies={"BTCUSDT": object()},
        execution_engine=object(),
    )

    with caplog.at_level("WARNING", logger="app.trading.orchestrator"):
        asyncio.run(orchestrator.run_once(timestamp=TIMESTAMP))

    assert "market_data=PARTIAL" in caplog.text
    assert "Market collection PARTIAL" in caplog.text
    assert orchestrator.last_market_collection_report is collection
    assert captured["market_collection_report"] is collection
    assert [call["symbol"] for call in orchestrator.trading_service.calls] == ["BTCUSDT"]


def test_orchestrator_collects_before_processing_symbols():
    from app.trading.orchestrator import TradingOrchestrator

    events = []

    collector = FakeCollector()
    collector.events = events

    service = FakeTradingService(events=events)

    strategies = {
        "BTCUSDT": object(),
        "ETHUSDT": object(),
    }

    orchestrator = TradingOrchestrator(
        collector=collector,
        trading_service=service,
        strategies=strategies,
        interval_seconds=60,
    )

    results = asyncio.run(
        orchestrator.run_once(timestamp=TIMESTAMP)
    )

    assert events == [
        "collect",
        "trade:BTCUSDT",
        "trade:ETHUSDT",
    ]

    assert collector.calls == 1
    assert len(service.calls) == 2

    assert results["BTCUSDT"].action == "HOLD"
    assert results["ETHUSDT"].action == "HOLD"


def test_orchestrator_passes_correct_strategy_and_timestamp():
    from app.trading.orchestrator import TradingOrchestrator

    collector = FakeCollector()
    service = FakeTradingService()

    btc_strategy = object()
    eth_strategy = object()

    orchestrator = TradingOrchestrator(
        collector=collector,
        trading_service=service,
        strategies={
            "BTCUSDT": btc_strategy,
            "ETHUSDT": eth_strategy,
        },
        interval_seconds=60,
    )

    asyncio.run(
        orchestrator.run_once(timestamp=TIMESTAMP)
    )

    assert service.calls == [
        {
            "symbol": "BTCUSDT",
            "strategy": btc_strategy,
            "timestamp": TIMESTAMP,
        },
        {
            "symbol": "ETHUSDT",
            "strategy": eth_strategy,
            "timestamp": TIMESTAMP,
        },
    ]


def test_orchestrator_isolates_symbol_failure():
    from app.trading.orchestrator import TradingOrchestrator

    collector = FakeCollector()

    service = FakeTradingService(
        errors={
            "BTCUSDT": RuntimeError("BTC failed"),
        }
    )

    orchestrator = TradingOrchestrator(
        collector=collector,
        trading_service=service,
        strategies={
            "BTCUSDT": object(),
            "ETHUSDT": object(),
        },
        interval_seconds=60,
    )

    results = asyncio.run(
        orchestrator.run_once(timestamp=TIMESTAMP)
    )

    assert "BTCUSDT" in results
    assert "ETHUSDT" in results

    assert results["BTCUSDT"].action == "REJECT"
    assert results["BTCUSDT"].reason == "trading service error"

    assert results["ETHUSDT"].action == "HOLD"


def test_orchestrator_rejects_invalid_interval():
    from app.trading.orchestrator import TradingOrchestrator

    with pytest.raises(ValueError, match="interval_seconds"):
        TradingOrchestrator(
            collector=FakeCollector(),
            trading_service=FakeTradingService(),
            strategies={"BTCUSDT": object()},
            interval_seconds=0,
        )


def test_orchestrator_requires_strategy_for_each_symbol():
    from app.trading.orchestrator import TradingOrchestrator

    with pytest.raises(ValueError, match="strategy"):
        TradingOrchestrator(
            collector=FakeCollector(),
            trading_service=FakeTradingService(),
            strategies={},
            interval_seconds=60,
        )


def test_orchestrator_run_can_be_cancelled():
    from app.trading.orchestrator import TradingOrchestrator

    class CancellingCollector:
        async def collect_once(self):
            raise asyncio.CancelledError

    orchestrator = TradingOrchestrator(
        collector=CancellingCollector(),
        trading_service=FakeTradingService(),
        strategies={"BTCUSDT": object()},
        interval_seconds=60,
    )

    async def scenario():
        await orchestrator.run()

    asyncio.run(scenario())


def test_orchestrator_rejects_invalid_constructor_dependencies():
    from app.trading.orchestrator import TradingOrchestrator

    with pytest.raises(ValueError, match="collector"):
        TradingOrchestrator(
            collector=None,
            trading_service=FakeTradingService(),
            strategies={"BTCUSDT": object()},
            interval_seconds=60,
        )

    with pytest.raises(ValueError, match="trading_service"):
        TradingOrchestrator(
            collector=FakeCollector(),
            trading_service=None,
            strategies={"BTCUSDT": object()},
            interval_seconds=60,
        )


# ---------------------------------------------------------------------
# Post-collection timestamp capture regression tests
# ---------------------------------------------------------------------


def test_orchestrator_captures_default_timestamp_after_collect_once(monkeypatch):
    import app.trading.orchestrator as orchestrator_module

    t_before = datetime(2026, 12, 14, 7, 31, 56, 374000, tzinfo=timezone.utc)
    t_after = datetime(2026, 12, 14, 7, 32, 1, 80000, tzinfo=timezone.utc)
    clock = {"current": t_before}

    class AdvancingDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            current = clock["current"]
            return current if tz is None else current.astimezone(tz)

    class AdvancingCollector(FakeCollector):
        async def collect_once(self):
            await super().collect_once()
            clock["current"] = t_after

    monkeypatch.setattr(orchestrator_module, "datetime", AdvancingDateTime)

    collector = AdvancingCollector()
    service = FakeTradingService()
    orchestrator = orchestrator_module.TradingOrchestrator(
        collector=collector,
        trading_service=service,
        strategies={"BTCUSDT": object()},
        interval_seconds=60,
    )

    asyncio.run(orchestrator.run_once())

    assert len(service.calls) == 1
    assert service.calls[0]["timestamp"] == t_after


def test_orchestrator_preserves_explicit_timestamp_even_when_clock_advances(monkeypatch):
    import app.trading.orchestrator as orchestrator_module

    clock = {"current": datetime(2026, 12, 14, 7, 31, 56, tzinfo=timezone.utc)}

    class AdvancingDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            current = clock["current"]
            return current if tz is None else current.astimezone(tz)

    class AdvancingCollector(FakeCollector):
        async def collect_once(self):
            await super().collect_once()
            clock["current"] = datetime(2026, 12, 14, 7, 32, 5, tzinfo=timezone.utc)

    monkeypatch.setattr(orchestrator_module, "datetime", AdvancingDateTime)

    collector = AdvancingCollector()
    service = FakeTradingService()
    orchestrator = orchestrator_module.TradingOrchestrator(
        collector=collector,
        trading_service=service,
        strategies={"BTCUSDT": object()},
        interval_seconds=60,
    )

    asyncio.run(orchestrator.run_once(timestamp=TIMESTAMP))

    assert service.calls[0]["timestamp"] == TIMESTAMP


def test_orchestrator_minute_boundary_rollover_keeps_fresh_candle_eligible(tmp_path, monkeypatch):
    import sqlite3
    from datetime import timedelta

    import app.trading.orchestrator as orchestrator_module
    import app.trading.price_provider as price_provider_module

    db_file = tmp_path / "isolated_candles.db"
    setup_conn = sqlite3.connect(db_file)
    setup_conn.execute(
        """
        CREATE TABLE market_candles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume REAL NOT NULL,
            timestamp TEXT NOT NULL
        )
        """
    )
    # Previous candle opened at 07:29:00 (closed at 07:30:00)
    setup_conn.execute(
        "INSERT INTO market_candles (symbol, timeframe, open, high, low, close, volume, timestamp) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("BTCUSDT", "1m", 47260.0, 47290.0, 47255.0, 47289.1, 5.1, "2026-12-14T07:29:00+00:00"),
    )
    setup_conn.commit()
    setup_conn.close()

    def connect_isolated():
        conn = sqlite3.connect(db_file)
        conn.row_factory = sqlite3.Row
        return conn

    monkeypatch.setattr(price_provider_module, "get_connection", connect_isolated)

    # Cycle starts 3.6s before the 07:32:00 minute boundary and finishes 1.08s after it.
    t_before = datetime(2026, 12, 14, 7, 31, 56, 374000, tzinfo=timezone.utc)
    t_after = datetime(2026, 12, 14, 7, 32, 1, 80000, tzinfo=timezone.utc)
    clock = {"current": t_before}

    class AdvancingDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            current = clock["current"]
            return current if tz is None else current.astimezone(tz)

    class BoundaryCrossingCollector(FakeCollector):
        async def collect_once(self):
            await super().collect_once()
            clock["current"] = t_after
            conn = sqlite3.connect(db_file)
            conn.execute(
                "INSERT INTO market_candles (symbol, timeframe, open, high, low, close, volume, timestamp) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("BTCUSDT", "1m", 47302.1, 47335.6, 47302.1, 47335.5, 9.0, "2026-12-14T07:31:00+00:00"),
            )
            conn.commit()
            conn.close()

    monkeypatch.setattr(orchestrator_module, "datetime", AdvancingDateTime)

    observed_quotes = []

    class MarkInspectingService(FakeTradingService):
        def process_symbol(self, *, symbol, strategy, timestamp):
            provider = price_provider_module.DatabaseMarkPriceProvider(timeframe="1m")
            quote = provider.get_mark_quote("BTCUSDT", evaluation_time=timestamp)
            observed_quotes.append((symbol, timestamp, quote))
            return super().process_symbol(symbol=symbol, strategy=strategy, timestamp=timestamp)

    orchestrator = orchestrator_module.TradingOrchestrator(
        collector=BoundaryCrossingCollector(),
        trading_service=MarkInspectingService(),
        strategies={"BTCUSDT": object(), "PAXGUSDT": object()},
        interval_seconds=60,
    )

    asyncio.run(orchestrator.run_once())

    assert len(observed_quotes) == 2
    for _, eval_ts, quote in observed_quotes:
        assert quote is not None
        assert quote.price == 47335.5
        assert quote.timestamp == datetime(2026, 12, 14, 7, 32, 0, tzinfo=timezone.utc)
        assert (eval_ts - quote.timestamp) <= timedelta(minutes=1)
