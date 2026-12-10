from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import pytest

from app.market.models import Candle
from app.strategy.stop_policy import StopPolicy
from app.database.connection import get_connection
from app.database.models import load_broker_orders
from app.trading.journal import initialize_trade_journal
from app.risk.manager import RiskManager
from app.risk.models import RiskConfig
from app.trading.broker import PaperBroker
from app.trading.execution import ExecutionEngine
from app.trading.position_manager import PositionManager
from app.trading.runner import PaperTradingRunner
from app.trading import intent_manager

try:
    from app.strategy.signal import TradingSignal  # type: ignore[reportMissingImports]
except ImportError:
    @dataclass
    class TradingSignal:
        symbol: str
        side: str
        price: float
        timestamp: datetime
        atr: Optional[float] = None


TIMESTAMP = datetime.now(timezone.utc)


def make_runner(defer_execution: bool = False) -> PaperTradingRunner:
    broker = PaperBroker(
        initial_cash=10_000.0,
        fee_rate=0.001,
    )

    risk_manager = RiskManager(
        initial_equity=10_000.0,
        config=RiskConfig(
            risk_per_trade=0.01,
            maximum_position_pct=1.0,
            minimum_position_size=0.0,
            max_concurrent_positions=3,
            daily_loss_limit_pct=0.05,
            max_drawdown_pct=0.10,
        ),
    )

    position_manager = PositionManager()

    engine = ExecutionEngine(
        broker=broker,
        risk_manager=risk_manager,
        position_manager=position_manager,
    )

    initialize_trade_journal()
    return PaperTradingRunner(
        execution_engine=engine,
        stop_policy=StopPolicy(
            atr_multiplier=1.5,
        ),
        defer_execution=defer_execution,
    )


def test_runner_opens_long_position():
    runner = make_runner()

    result = runner.open(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TIMESTAMP,
    )

    assert result.action == "OPEN"
    assert result.execution is not None
    assert result.execution.result.success


def test_runner_opens_short_position():
    runner = make_runner()

    result = runner.open(
        symbol="BTCUSDT",
        side="SHORT",
        entry_price=100.0,
        stop_price=105.0,
        timestamp=TIMESTAMP,
    )

    assert result.action == "OPEN"
    assert result.execution is not None
    assert result.execution.result.success


def test_runner_rejects_duplicate_position():
    runner = make_runner()

    runner.open(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TIMESTAMP,
    )

    result = runner.open(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=101.0,
        stop_price=96.0,
        timestamp=TIMESTAMP,
    )

    assert result.action == "OPEN"
    assert result.execution is None
    assert result.reason == "position already exists"


def test_runner_closes_position():
    runner = make_runner()

    runner.open(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TIMESTAMP,
    )

    result = runner.close(
        symbol="BTCUSDT",
        exit_price=110.0,
        timestamp=TIMESTAMP,
    )

    assert result.action == "CLOSE"
    assert result.execution is not None
    assert result.execution.result.success
    assert result.execution.pnl is not None
    assert result.execution.pnl > 0


def test_runner_rejects_close_without_position():
    runner = make_runner()

    result = runner.close(
        symbol="BTCUSDT",
        exit_price=100.0,
        timestamp=TIMESTAMP,
    )

    assert result.action == "CLOSE"
    assert result.execution is None
    assert result.reason == "no open position"

def setup_function():
    initialize_trade_journal()

    connection = get_connection()

    try:
        connection.execute("DELETE FROM trade_journal")
        connection.commit()
    finally:
        connection.close()

def test_runner_persists_closed_trade():
    runner = make_runner()

    runner.open(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TIMESTAMP,
    )

    result = runner.close(
        symbol="BTCUSDT",
        exit_price=110.0,
        timestamp=TIMESTAMP,
        exit_reason="take_profit",
    )

    assert result.execution is not None
    assert result.execution.result.success

    connection = get_connection()

    try:
        row = connection.execute(
            """
            SELECT
                symbol,
                side,
                quantity,
                entry_price,
                exit_price,
                pnl,
                fee,
                status,
                exit_reason
            FROM trade_journal
            ORDER BY id DESC
            LIMIT 1
            """
        ).fetchone()

        assert row is not None
        assert row["symbol"] == "BTCUSDT"
        assert row["side"] == "LONG"
        assert row["quantity"] > 0
        assert row["entry_price"] == 100.0
        assert row["exit_price"] == 110.0
        assert row["pnl"] > 0
        assert row["fee"] >= 0
        assert row["status"] == "CLOSED"
        assert row["exit_reason"] == "take_profit"

    finally:
        connection.close()

def test_long_stop_closes_existing_position_on_candle_trigger():
    runner = make_runner()

    timestamp = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    opened = runner.open(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=timestamp,
    )

    assert opened.execution is not None
    assert opened.execution.result.success

    class FlatStrategy:
        def generate_signal(self, *, symbol, candles):
            return TradingSignal(
                symbol=symbol,
                side="FLAT",
                price=100.0,
                timestamp=timestamp,
                atr=None,
            )

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=[
            {
                "open": 100.0,
                "high": 101.0,
                "low": 94.0,
                "close": 100.0,
                "timestamp": timestamp,
            }
        ],
        strategy=FlatStrategy(),
        timestamp=timestamp,
    )

    assert result.action == "CLOSE"
    assert result.execution is not None
    assert result.execution.result.success
    assert result.reason == "stop loss"


def test_short_stop_closes_existing_position_on_candle_trigger():
    runner = make_runner()

    timestamp = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    opened = runner.open(
        symbol="BTCUSDT",
        side="SHORT",
        entry_price=100.0,
        stop_price=105.0,
        timestamp=timestamp,
    )

    assert opened.execution is not None
    assert opened.execution.result.success

    class FlatStrategy:
        def generate_signal(self, *, symbol, candles):
            return TradingSignal(
                symbol=symbol,
                side="FLAT",
                price=100.0,
                timestamp=timestamp,
                atr=None,
            )

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=[
            {
                "open": 100.0,
                "high": 106.0,
                "low": 99.0,
                "close": 100.0,
                "timestamp": timestamp,
            }
        ],
        strategy=FlatStrategy(),
        timestamp=timestamp,
    )

    assert result.action == "CLOSE"
    assert result.execution is not None
    assert result.execution.result.success
    assert result.reason == "stop loss"

def test_stop_does_not_close_position_when_candle_does_not_trigger():
    runner = make_runner()

    timestamp = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    opened = runner.open(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=timestamp,
    )

    assert opened.execution is not None
    assert opened.execution.result.success

    class FlatStrategy:
        def generate_signal(self, *, symbol, candles):
            return TradingSignal(
                symbol=symbol,
                side="FLAT",
                price=100.0,
                timestamp=timestamp,
                atr=None,
            )

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=[
            {
                "open": 100.0,
                "high": 101.0,
                "low": 96.0,
                "close": 100.0,
                "timestamp": timestamp,
            }
        ],
        strategy=FlatStrategy(),
        timestamp=timestamp,
    )

    assert result.action == "HOLD"
    assert result.execution is None
    assert result.reason == "strategy returned FLAT"

def test_stop_loss_closes_position_at_stop_price_and_persists_reason():
    runner = make_runner()

    timestamp = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    opened = runner.open(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=timestamp,
    )

    assert opened.execution is not None
    assert opened.execution.result.success

    class FlatStrategy:
        def generate_signal(self, *, symbol, candles):
            return TradingSignal(
                symbol=symbol,
                side="FLAT",
                price=100.0,
                timestamp=timestamp,
                atr=None,
            )

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=[
            {
                "open": 100.0,
                "high": 101.0,
                "low": 94.0,
                "close": 100.0,
                "timestamp": timestamp,
            }
        ],
        strategy=FlatStrategy(),
        timestamp=timestamp,
    )

    assert result.action == "CLOSE"
    assert result.execution is not None
    assert result.execution.result.success
    assert result.reason == "stop loss"

    assert (
        runner.execution_engine.position_manager.get_position(
            "BTCUSDT"
        )
        is None
    )

    assert result.execution.result.execution_price == 95.0

    connection = get_connection()

    try:
        row = connection.execute(
            """
            SELECT
                symbol,
                exit_price,
                status,
                exit_reason
            FROM trade_journal
            ORDER BY id DESC
            LIMIT 1
            """
        ).fetchone()

        assert row is not None
        assert row["symbol"] == "BTCUSDT"
        assert row["exit_price"] == 95.0
        assert row["status"] == "CLOSED"
        assert row["exit_reason"] == "stop loss"

    finally:
        connection.close()

def test_long_stop_gap_uses_candle_open_price():
    runner = make_runner()

    timestamp = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    opened = runner.open(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=timestamp,
    )

    assert opened.execution is not None
    assert opened.execution.result.success

    class FlatStrategy:
        def generate_signal(self, *, symbol, candles):
            return TradingSignal(
                symbol=symbol,
                side="FLAT",
                price=90.0,
                timestamp=timestamp,
                atr=None,
            )

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=[
            {
                "open": 90.0,
                "high": 93.0,
                "low": 88.0,
                "close": 91.0,
                "timestamp": timestamp,
            }
        ],
        strategy=FlatStrategy(),
        timestamp=timestamp,
    )

    assert result.action == "CLOSE"
    assert result.execution is not None
    assert result.execution.result.success
    assert result.reason == "stop loss"

    assert result.execution.result.execution_price == 90.0

    assert (
        runner.execution_engine.position_manager.get_position(
            "BTCUSDT"
        )
        is None
    )

def test_short_stop_gap_uses_candle_open_price():
    runner = make_runner()

    timestamp = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    opened = runner.open(
        symbol="BTCUSDT",
        side="SHORT",
        entry_price=100.0,
        stop_price=105.0,
        timestamp=timestamp,
    )

    assert opened.execution is not None
    assert opened.execution.result.success

    class FlatStrategy:
        def generate_signal(self, *, symbol, candles):
            return TradingSignal(
                symbol=symbol,
                side="FLAT",
                price=110.0,
                timestamp=timestamp,
                atr=None,
            )

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=[
            {
                "open": 110.0,
                "high": 115.0,
                "low": 108.0,
                "close": 111.0,
                "timestamp": timestamp,
            }
        ],
        strategy=FlatStrategy(),
        timestamp=timestamp,
    )

    assert result.action == "CLOSE"
    assert result.execution is not None
    assert result.execution.result.success
    assert result.reason == "stop loss"

    assert result.execution.result.execution_price == 110.0

    assert (
        runner.execution_engine.position_manager.get_position(
            "BTCUSDT"
        )
        is None
    )

# --- deferred (strict next-candle) execution: runner-level behaviour --------
#
# Deeper scenarios (expiry boundary, reversal, crash recovery, entry-bar
# stop, parity) live in tests/test_deferred_execution.py.

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
T1 = datetime(2026, 1, 1, 12, 1, tzinfo=timezone.utc)


def bar(ts, o, h, l, c):
    return {
        "open": o,
        "high": h,
        "low": l,
        "close": c,
        "timeframe": "1m",
        "timestamp": ts,
    }


class ConstantStrategy:
    def __init__(self, side, atr=1.0, price=100.0):
        self.side = side
        self.atr = atr
        self.price = price

    def generate_signal(self, *, symbol, candles):
        return TradingSignal(
            symbol=symbol,
            side=self.side,
            price=self.price,
            timestamp=candles[-1].timestamp,
            atr=None if self.side == "FLAT" else self.atr,
        )


def all_intents():
    return intent_manager.load_pending_intents()


def test_runner_process_candles_accepts_candle_objects():
    runner = make_runner(defer_execution=True)

    class LongStrategy:
        def generate_signal(self, *, symbol, candles):
            assert all(isinstance(candle, Candle) for candle in candles)

            return TradingSignal(
                symbol=symbol,
                side="LONG",
                price=candles[-1].close,
                timestamp=T1,
                atr=2.0,
            )

    candles = [
        Candle(
            symbol="BTCUSDT",
            timeframe="1m",
            open=100.0,
            high=102.0,
            low=99.0,
            close=101.0,
            volume=1000.0,
            timestamp=T0,
        ),
        Candle(
            symbol="BTCUSDT",
            timeframe="1m",
            open=101.0,
            high=104.0,
            low=100.0,
            close=103.0,
            volume=1100.0,
            timestamp=T1,
        ),
    ]

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=candles,
        strategy=LongStrategy(),
        timestamp=T1,
    )

    assert result.action == "PERSISTED_INTENT"
    assert result.execution is None

    intents = all_intents()

    assert len(intents) == 1
    assert intents[0].symbol == "BTCUSDT"
    assert intents[0].side == "LONG"
    assert intents[0].status == "PENDING"
    assert intents[0].atr == 2.0
    assert intents[0].source_candle_timestamp == T1
    assert (
        runner.execution_engine.position_manager.get_position("BTCUSDT")
        is None
    )


def test_signal_creates_pending_intent_and_does_not_open():
    runner = make_runner(defer_execution=True)

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=[bar(T0, 100.0, 101.0, 99.0, 100.0)],
        strategy=ConstantStrategy("LONG", atr=2.0, price=110.0),
        timestamp=T0,
    )

    assert result.action == "PERSISTED_INTENT"
    assert runner.execution_engine.position_manager.get_position("BTCUSDT") is None
    assert runner.execution_engine.broker.positions == {}
    assert runner.execution_engine.broker.cash == 10_000.0
    assert [i.status for i in all_intents()] == ["PENDING"]


def test_next_candle_executes_pending_intent_and_marks_executed():
    runner = make_runner(defer_execution=True)

    first = runner.process_candles(
        symbol="BTCUSDT",
        candles=[bar(T0, 100.0, 101.0, 99.0, 100.0)],
        strategy=ConstantStrategy("LONG", atr=1.5),
        timestamp=T0,
    )

    assert first.action == "PERSISTED_INTENT"

    pending = all_intents()
    assert len(pending) == 1
    intent_id = pending[0].intent_id

    second = runner.process_candles(
        symbol="BTCUSDT",
        candles=[
            bar(T0, 100.0, 101.0, 99.0, 100.0),
            bar(T1, 102.0, 103.0, 101.0, 102.0),
        ],
        strategy=ConstantStrategy("FLAT"),
        timestamp=T1,
    )

    assert second.action == "INTENT_EXECUTED"

    position = runner.execution_engine.position_manager.get_position("BTCUSDT")

    assert position is not None
    assert position.side == "LONG"
    assert position.entry_price == 102.0
    assert position.entry_time == T1
    assert position.stop_price == pytest.approx(102.0 - 1.5 * 1.5)
    assert position.trade_id == intent_id

    stored = intent_manager.get_intent(intent_id)

    assert stored.status == "EXECUTED"
    assert stored.executed_at == T1
    assert stored.trade_id == intent_id
    assert stored.closed_trade_id is None
    assert [i.status for i in all_intents()] == ["EXECUTED"]


def test_source_candle_does_not_execute_intent():
    runner = make_runner(defer_execution=True)
    candles = [bar(T0, 100.0, 101.0, 99.0, 100.0)]
    strategy = ConstantStrategy("LONG", atr=1.0)

    first = runner.process_candles(
        symbol="BTCUSDT", candles=candles, strategy=strategy, timestamp=T0
    )
    assert first.action == "PERSISTED_INTENT"

    again = runner.process_candles(
        symbol="BTCUSDT", candles=candles, strategy=strategy, timestamp=T0
    )

    assert again.action == "HOLD"
    assert again.reason == "intent already exists"
    assert runner.execution_engine.position_manager.get_position("BTCUSDT") is None

    intents = all_intents()

    assert len(intents) == 1
    assert intents[0].status == "PENDING"


def test_duplicate_processing_is_safe():
    runner = make_runner(defer_execution=True)
    strategy = ConstantStrategy("LONG", atr=1.0)

    runner.process_candles(
        symbol="BTCUSDT",
        candles=[bar(T0, 100.0, 101.0, 99.0, 100.0)],
        strategy=strategy,
        timestamp=T0,
    )

    batch = [
        bar(T0, 100.0, 101.0, 99.0, 100.0),
        bar(T1, 105.0, 106.0, 104.0, 105.0),
    ]

    executed = runner.process_candles(
        symbol="BTCUSDT", candles=batch, strategy=strategy, timestamp=T1
    )

    assert executed.action == "INTENT_EXECUTED"

    broker = runner.execution_engine.broker
    cash_after_execution = broker.cash
    positions_after_execution = dict(broker.positions)

    for _ in range(3):
        replay = runner.process_candles(
            symbol="BTCUSDT", candles=batch, strategy=strategy, timestamp=T1
        )

        assert replay.action == "HOLD"
        assert replay.reason == "existing position matches signal"

    intents = all_intents()

    assert [i.status for i in intents] == ["EXECUTED"]
    assert broker.cash == cash_after_execution
    assert broker.positions == positions_after_execution
    assert len(load_broker_orders()) == 1
    assert (
        runner.execution_engine.position_manager.get_position("BTCUSDT")
        .trade_id
        == intents[0].intent_id
    )


def test_strategy_price_is_ignored_on_execution():
    runner = make_runner(defer_execution=True)
    strategy = ConstantStrategy("LONG", atr=1.0, price=9999.0)

    runner.process_candles(
        symbol="BTCUSDT",
        candles=[bar(T0, 100.0, 101.0, 99.0, 100.0)],
        strategy=strategy,
        timestamp=T0,
    )

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=[
            bar(T0, 100.0, 101.0, 99.0, 100.0),
            bar(T1, 123.45, 124.0, 122.0, 123.45),
        ],
        strategy=strategy,
        timestamp=T1,
    )

    assert result.action == "INTENT_EXECUTED"

    position = runner.execution_engine.position_manager.get_position("BTCUSDT")

    assert position is not None
    assert position.entry_price == 123.45

    ledger = load_broker_orders()

    assert len(ledger) == 1
    assert ledger[0]["price"] == 123.45
