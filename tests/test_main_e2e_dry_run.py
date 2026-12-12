"""
Phase 5 P1: isolated end-to-end dry run of the real ``app.main.main()``
pipeline plus deferred-startup crash-recovery scenarios.

Everything real runs here: MarketWarmup, MarketCollector, StrategyEngine,
PaperTradingRunner, TradingCoordinator, MarketTradingService,
TradingOrchestrator, ExecutionEngine, PaperBroker, RiskManager,
PositionManager and reconcile_trading_state. The only substituted
collaborators are the Binance provider (deterministic fake, no network)
and the orchestrator sleep (counts cycles, then cancels cleanly).

The autouse conftest fixture points the SQLite database at a per-test
temporary file; every test additionally asserts the production database
path is not in use. No live exchange is ever contacted.
"""

import asyncio
import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.main as main_module
import app.trading.orchestrator as orchestrator_module
from app.database import connection as connection_module
from app.database.models import (
    initialize_candle_database,
    initialize_database,
    initialize_pending_intents_database,
    initialize_position_database,
    load_broker_order,
    load_broker_orders,
    load_candles,
    save_candles,
)
from app.market.models import Candle, Ticker
from app.strategy.engine import StrategyEngine
from app.strategy.stop_policy import StopPolicy
from app.trading import intent_manager
from app.trading.bootstrap import create_paper_trading_engine
from app.trading.journal import load_all_trades
from app.trading.position_manager import PositionManager
from app.trading.reporting import main as reporting_main
from app.trading.runner import PaperTradingRunner

PRODUCTION_DATABASE_PATH = Path(r"E:\ATLAS\data\atlas.db")
INITIAL_CASH = 10_000.0
BAR_BASE = datetime(2026, 2, 12, tzinfo=timezone.utc)


def _assert_isolated_database():
    assert (
        connection_module.DATABASE_PATH.resolve()
        != PRODUCTION_DATABASE_PATH.resolve()
    )


def _candle(symbol, open_price, close_price, timestamp):
    return Candle(
        symbol=symbol,
        timeframe="1m",
        open=open_price,
        high=max(open_price, close_price) * 1.02,
        low=min(open_price, close_price) * 0.98,
        close=close_price,
        volume=1.0,
        timestamp=timestamp,
    )


class FakeBinanceProvider:
    """
    Deterministic stand-in for BinanceProvider.

    Holds a historical close sequence (served to MarketWarmup) and a live
    close sequence (one candle per ``get_candles`` call, advancing).
    Timestamps are anchored at construction time so the database mark
    provider sees fresh marks: the newest live candle opens 70s in the
    past (so it closed 10s in the past), earlier candles 10s apart.
    """

    def __init__(self, *, historical_closes, live_closes, symbols=("BTCUSDT",)):
        now = datetime.now(timezone.utc)
        self._symbols = list(symbols)
        self._historical: dict[str, list[Candle]] = {}
        self._live: dict[str, list[Candle]] = {}
        self._live_index = 0

        live_count = len(live_closes)

        for symbol in self._symbols:
            previous = historical_closes[0] if historical_closes else 100.0
            historical = []

            for index, close in enumerate(historical_closes):
                offset = 70 + 10 * (live_count + len(historical_closes) - 1 - index)
                historical.append(
                    _candle(symbol, previous, close, now - timedelta(seconds=offset))
                )
                previous = close

            self._historical[symbol] = historical

            live = []

            for index, close in enumerate(live_closes):
                offset = 70 + 10 * (live_count - 1 - index)
                live.append(
                    _candle(symbol, previous, close, now - timedelta(seconds=offset))
                )
                previous = close

            self._live[symbol] = live

        self._last_close = {
            symbol: (live_closes[-1] if live_closes else historical_closes[-1])
            for symbol in self._symbols
        }
        self._now = now

    async def get_historical_candles(
        self, *, symbol: str, timeframe: str = "1m", limit: int = 100
    ) -> list[Candle]:
        return list(self._historical.get(symbol, []))[-limit:]

    async def get_tickers(self, symbols: list[str]) -> list[Ticker]:
        return [
            Ticker(
                symbol=symbol,
                price=self._last_close[symbol],
                price_change_24h=0.0,
                high_24h=self._last_close[symbol] * 1.02,
                low_24h=self._last_close[symbol] * 0.98,
                volume_24h=1.0,
                timestamp=self._now,
            )
            for symbol in symbols
            if symbol in self._last_close
        ]

    async def get_candles(
        self, symbols: list[str], *, timeframe: str = "1m"
    ) -> list[Candle]:
        result = []

        for symbol in symbols:
            live = self._live.get(symbol, [])

            if live:
                index = min(self._live_index, len(live) - 1)
                result.append(live[index])

        self._live_index += 1
        return result


def _configure_main(monkeypatch, provider, *, defer_execution):
    monkeypatch.setattr(
        main_module,
        "settings",
        SimpleNamespace(
            environment="e2e-test",
            symbols=["BTCUSDT"],
            market_poll_interval_seconds=60,
            defer_execution=defer_execution,
        ),
    )
    monkeypatch.setattr(main_module, "BinanceProvider", lambda: provider)


def _patch_orchestrator_sleep(monkeypatch, *, cycles):
    """
    Let TradingOrchestrator.run() execute ``cycles`` real run_once()
    cycles, then raise CancelledError on the next sleep so run()
    returns cleanly (it catches CancelledError).
    """
    real_sleep = asyncio.sleep
    state = {"calls": 0}

    async def fake_sleep(delay):
        state["calls"] += 1

        if state["calls"] >= cycles:
            raise asyncio.CancelledError()

        await real_sleep(0)

    monkeypatch.setattr(orchestrator_module.asyncio, "sleep", fake_sleep)


def _initialize_databases():
    initialize_database()
    initialize_candle_database()
    initialize_position_database()
    initialize_pending_intents_database()


def _force_intent_status(intent_id, status):
    connection = sqlite3.connect(connection_module.DATABASE_PATH)
    try:
        connection.execute(
            "UPDATE pending_intents SET status = ? WHERE intent_id = ?",
            (status, intent_id),
        )
        connection.commit()
    finally:
        connection.close()


def _count_rows(table, where="", params=()):
    connection = sqlite3.connect(connection_module.DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    try:
        row = connection.execute(
            f"SELECT COUNT(*) AS n FROM {table} {where}", params
        ).fetchone()
        return row["n"]
    finally:
        connection.close()


def _bar(index, open_price, high, low, close_price):
    return Candle(
        symbol="BTCUSDT",
        timeframe="1m",
        open=open_price,
        high=high,
        low=low,
        close=close_price,
        volume=1.0,
        timestamp=BAR_BASE + timedelta(minutes=index),
    )


# ---------------------------------------------------------------------------
# Default (non-deferred) end-to-end dry run
# ---------------------------------------------------------------------------


def test_e2e_main_dry_run_default_mode_executes_trades_and_logs_health(
    monkeypatch, caplog, capsys
):
    _assert_isolated_database()

    # Flat warmup baseline, then a sharp upward jump (SMA fast > slow ->
    # BUY/LONG), one continuation candle (hold), then a sharp downward
    # reversal through the ATR stop (SELL close into the journal).
    provider = FakeBinanceProvider(
        historical_closes=[100.0] * 10,
        live_closes=[128.0, 130.0, 95.0],
    )
    _configure_main(monkeypatch, provider, defer_execution=False)
    _patch_orchestrator_sleep(monkeypatch, cycles=3)

    caplog.set_level(logging.INFO)

    asyncio.run(main_module.main())

    capsys.readouterr()  # drain the startup banner before the CLI capture

    # Warmup + collected candles and tickers were persisted to SQLite.
    assert len(load_candles(symbol="BTCUSDT", timeframe="1m")) == 13
    assert _count_rows("market_ticks", "WHERE symbol = ?", ("BTCUSDT",)) == 3

    # A full trade lifecycle opened and closed into the journal.
    trades = load_all_trades()
    assert len(trades) >= 1
    net_pnl = sum(float(row["pnl"]) for row in trades)

    # The orchestrator emitted structured health logs at INFO level.
    health_lines = [
        record
        for record in caplog.records
        if record.name == "app.trading.orchestrator"
        and record.levelno == logging.INFO
        and "Operator health [cycle=" in record.getMessage()
    ]
    assert health_lines

    # The read-only operator CLI reports a healthy, reconciled book.
    exit_code = reporting_main(["--json", "--strict-exit"])
    captured = capsys.readouterr()

    assert exit_code == 0

    payload = json.loads(captured.out)

    assert payload["healthy"] is True
    assert payload["open_position_count"] == 0
    assert payload["cash"] == pytest.approx(INITIAL_CASH + net_pnl, abs=1e-6)


# ---------------------------------------------------------------------------
# Deferred startup crash recovery
# ---------------------------------------------------------------------------


def test_e2e_main_deferred_startup_releases_unexecuted_intent_and_runs(
    monkeypatch,
):
    _assert_isolated_database()
    _initialize_databases()

    # A crash after claiming the intent but before any broker order.
    now = datetime.now(timezone.utc)
    intent_manager.create_intent(
        intent_id="crash-unapplied-1",
        symbol="BTCUSDT",
        side="LONG",
        decision_timestamp=now - timedelta(hours=2),
        source_candle_timestamp=now - timedelta(hours=2),
        atr=1.0,
        reason="strategy_signal",
    )
    assert intent_manager.claim_for_execution("crash-unapplied-1")
    assert intent_manager.get_intent("crash-unapplied-1").status == "EXECUTING"

    provider = FakeBinanceProvider(
        historical_closes=[100.0] * 10,
        live_closes=[100.0],
    )
    _configure_main(monkeypatch, provider, defer_execution=True)
    _patch_orchestrator_sleep(monkeypatch, cycles=1)

    asyncio.run(main_module.main())

    # Reconciliation released the unapplied intent (PENDING, then expired
    # by the normal eligibility check during the cycle) and the cycle ran.
    assert intent_manager.get_intent("crash-unapplied-1").status != "EXECUTING"
    assert len(load_candles(symbol="BTCUSDT", timeframe="1m")) >= 1


def test_e2e_main_deferred_startup_recovers_consistent_open_trade(monkeypatch):
    _assert_isolated_database()
    _initialize_databases()

    # Pre-crash: a real deferred execution opens a LONG position.
    engine = create_paper_trading_engine(initial_cash=INITIAL_CASH)
    runner = PaperTradingRunner(
        execution_engine=engine,
        stop_policy=StopPolicy(atr_multiplier=1.5),
        defer_execution=True,
    )
    strategy = StrategyEngine(
        fast_period=3,
        slow_period=5,
        atr_period=3,
        minimum_atr=0.0,
    )

    bars = [
        _bar(0, 100.0, 101.0, 99.0, 100.0),
        _bar(1, 100.0, 101.0, 99.0, 100.0),
        _bar(2, 100.0, 101.0, 99.0, 100.0),
        _bar(3, 100.0, 101.0, 99.0, 100.0),
        _bar(4, 100.0, 131.0, 99.0, 128.0),
    ]
    # Persist the bars so database marks exist for the pre-crash engine.
    save_candles(bars)

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=bars,
        strategy=strategy,
        timestamp=BAR_BASE + timedelta(minutes=4),
    )
    assert result.action == "PERSISTED_INTENT"

    intent = intent_manager.load_pending_intents(status="PENDING")[0]

    successor = _bar(5, 128.0, 131.0, 125.0, 130.0)
    save_candles([successor])

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=[*bars, successor],
        strategy=strategy,
        timestamp=BAR_BASE + timedelta(minutes=5),
    )

    assert result.action == "INTENT_EXECUTED"
    assert intent_manager.get_intent(intent.intent_id).status == "EXECUTED"
    assert engine.position_manager.get_position("BTCUSDT") is not None

    open_order = load_broker_order(f"{intent.intent_id}:open")
    assert open_order["status"] == "FILLED"

    orders_before = [row["order_id"] for row in load_broker_orders()]

    # Simulate a crash after execution but before the intent was finalized:
    # broker order and Position are intact, the intent is left EXECUTING.
    _force_intent_status(intent.intent_id, "EXECUTING")

    provider = FakeBinanceProvider(
        historical_closes=[500.0] * 10,
        live_closes=[500.0],
    )
    _configure_main(monkeypatch, provider, defer_execution=True)
    _patch_orchestrator_sleep(monkeypatch, cycles=1)

    asyncio.run(main_module.main())

    # Startup reconciliation resolved the intent back to EXECUTED, the
    # open position survived, and nothing was executed a second time.
    assert intent_manager.get_intent(intent.intent_id).status == "EXECUTED"
    assert [row["order_id"] for row in load_broker_orders()] == orders_before

    restored = PositionManager()
    restored.load_positions()
    assert restored.get_position("BTCUSDT") is not None


def test_e2e_main_aborts_with_system_exit_on_corrupt_ledger(monkeypatch):
    _assert_isolated_database()
    _initialize_databases()

    # Pre-crash partial write: the broker filled an order, but no Position
    # record, intent or journal row was ever created for it.
    engine = create_paper_trading_engine(initial_cash=INITIAL_CASH)
    engine.broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=1.0,
        price=100.0,
        timestamp=BAR_BASE,
        order_id="corrupt-1:open",
    )

    invoked = []

    class RecordingWarmup:
        def __init__(self, **kwargs):
            invoked.append("warmup")

        async def warmup(self):
            return {}

    class RecordingOrchestrator:
        def __init__(self, **kwargs):
            invoked.append("orchestrator")

        async def run(self):
            return None

    provider = FakeBinanceProvider(
        historical_closes=[100.0],
        live_closes=[100.0],
    )
    _configure_main(monkeypatch, provider, defer_execution=True)
    monkeypatch.setattr(main_module, "MarketWarmup", RecordingWarmup)
    monkeypatch.setattr(
        main_module, "TradingOrchestrator", RecordingOrchestrator
    )

    with pytest.raises(SystemExit) as excinfo:
        asyncio.run(main_module.main())

    assert "cannot be reconciled safely" in str(excinfo.value)
    assert invoked == []
