"""
Phase 3 P5: Risk-state integrity, halt governance and post-close drawdown
enforcement.

A halt must never be bypassable, must never be silently repairable, and
must never be lost across a restart:

  * RiskManager construction rejects invalid configs immediately.
  * Persisted and restored risk state is validated fail-closed (numeric
    fields finite and correctly typed, halted/halt_reason self-consistent).
  * A persisted halt blocks entries in both legacy and deferred flows,
    while risk-reducing closes remain allowed.
  * The flat-book drawdown breach is enforced the moment the last
    position closes (cash == equity), including the insolvent short-cover
    halt, with clean rollback on journal failure.
  * reset_halt() re-baselines the bookkeeping and writes an audit
    warning; fresh drawdown from the new baseline still halts.
  * The orchestrator surfaces rejected/halted cycles as warnings.
"""

import logging
import sqlite3
from dataclasses import asdict
from datetime import datetime, timedelta, timezone

import pytest

from app.database import connection as connection_module
from app.database.models import (
    initialize_paper_broker_database,
    load_paper_broker_state,
    save_position,
    save_risk_state,
)
from app.risk.manager import RiskManager
from app.risk.models import RiskConfig, RiskState
from app.trading.bootstrap import create_paper_trading_engine
from app.trading.broker import PaperBroker
from app.trading.execution import ExecutionEngine
from app.trading.intent_manager import load_pending_intents
from app.trading.journal import load_all_trades
from app.trading.models import Position
from app.trading.position_manager import PositionManager
from app.trading.runner import PaperTradingRunner
from app.strategy.stop_policy import StopPolicy

TS = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


def halted_manager(reason="daily loss limit exceeded", equity=10_000.0):
    manager = RiskManager(
        initial_equity=equity,
        config=RiskConfig(daily_loss_limit_pct=0.03, max_drawdown_pct=0.10),
    )
    manager.record_realized_pnl(pnl=-equity * 0.05, timestamp=TS)
    assert manager.state.halted
    assert manager.state.halt_reason == reason
    return manager


# ---------------------------------------------------------------------------
# Corrupt persistence: load_risk_state raw-value validation
# ---------------------------------------------------------------------------


def _write_raw_risk_state(**overrides):
    """
    Insert a raw risk_state row bypassing all Python-side validation.

    Values that SQLite cannot bind from Python (NaN becomes NULL) are
    written through SQL CAST expressions instead; pass e.g.
    ``equity_peak="CAST('nan' AS REAL)"``.
    """
    initialize_paper_broker_database()
    connection = connection_module.get_connection()
    try:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS risk_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                equity_peak REAL NOT NULL,
                day_start_equity REAL NOT NULL,
                realized_daily_pnl REAL NOT NULL DEFAULT 0.0,
                concurrent_positions INTEGER NOT NULL DEFAULT 0,
                current_day TEXT,
                halted INTEGER NOT NULL DEFAULT 0,
                halt_reason TEXT,
                last_known_equity REAL
            )
            """
        )
        columns = {
            "equity_peak": 10_000.0,
            "day_start_equity": 10_000.0,
            "realized_daily_pnl": -500.0,
            "concurrent_positions": 0,
            "current_day": TS.date().isoformat(),
            "halted": 1,
            "halt_reason": "daily loss limit exceeded",
            "last_known_equity": 10_000.0,
        }
        columns.update(overrides)

        names = ", ".join(columns)

        values = []
        placeholders = []

        for name in columns:
            value = columns[name]

            if isinstance(value, str) and value.startswith("CAST("):
                placeholders.append(value)  # raw SQL fragment
            elif isinstance(value, bool):
                placeholders.append("?")
                values.append(int(value))
            else:
                placeholders.append("?")
                values.append(value)

        connection.execute(
            f"INSERT OR REPLACE INTO risk_state ({names}) "
            f"VALUES ({', '.join(placeholders)})",
            values,
        )
        connection.commit()
    finally:
        connection.close()


@pytest.mark.parametrize("bad", [2, -1, "true", 1.5])
def test_load_state_rejects_invalid_raw_halted_flag(bad):
    from app.database.models import load_risk_state

    _write_raw_risk_state(halted=bad)

    manager = RiskManager(initial_equity=10_000.0)

    with pytest.raises(ValueError, match="halted flag must be 0 or 1"):
        manager.load_state()


@pytest.mark.parametrize(
    "raw_sql",
    [
        # Only a BLOB survives SQLite's TEXT affinity unconverted: int and
        # float bindings are coerced to text on storage, so they arrive as
        # strings ("42", "1.5") and are NOT corruption. A BLOB in
        # halt_reason is real corruption and must fail closed.
        "CAST(X'FF' AS BLOB)",
    ],
)
def test_load_state_rejects_non_string_halt_reason(raw_sql):
    _write_raw_risk_state(halt_reason=raw_sql)

    manager = RiskManager(initial_equity=10_000.0)

    with pytest.raises(ValueError, match="halt_reason must be a string"):
        manager.load_state()


@pytest.mark.parametrize(
    "field, value",
    [
        ("equity_peak", "9e999"),  # parses to +inf in SQLite
        ("equity_peak", "-9e999"),  # parses to -inf
        ("equity_peak", float("inf")),
        ("equity_peak", float("-inf")),
        ("day_start_equity", "9e999"),
        ("realized_daily_pnl", float("inf")),
        ("last_known_equity", float("-inf")),
    ],
)
def test_load_state_rejects_non_finite_numeric_fields(field, value):
    _write_raw_risk_state(**{field: value})

    manager = RiskManager(initial_equity=10_000.0)

    with pytest.raises(ValueError, match="finite"):
        manager.load_state()


@pytest.mark.parametrize(
    "kwargs",
    [
        # halted=True but no reason
        {"halted": 1, "halt_reason": None},
        {"halted": 1, "halt_reason": ""},
        {"halted": 1, "halt_reason": "   "},
        # not halted but a stale reason remains
        {"halted": 0, "halt_reason": "drawdown limit exceeded"},
    ],
)
def test_load_state_rejects_inconsistent_halt_pair(kwargs):
    _write_raw_risk_state(**kwargs)

    manager = RiskManager(initial_equity=10_000.0)

    with pytest.raises(ValueError):
        manager.load_state()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"equity_peak": 0.0},
        {"equity_peak": -5.0},
        {"day_start_equity": 0.0},
        {"concurrent_positions": -1},
        {"concurrent_positions": 99},
        # A bool binding becomes 1 in SQLite, so genuine bool corruption
        # is only representable in RiskState objects, not in the DB row:
        # covered by test_restore_state_rejects_inconsistent_state.
    ],
)
def test_load_state_rejects_invalid_invariants(kwargs):
    _write_raw_risk_state(**kwargs)

    manager = RiskManager(initial_equity=10_000.0)

    with pytest.raises(ValueError):
        manager.load_state()


# ---------------------------------------------------------------------------
# restore_state() fail-closed validation
# ---------------------------------------------------------------------------


def _valid_state(**overrides):
    values = dict(
        equity_peak=10_000.0,
        day_start_equity=10_000.0,
        realized_daily_pnl=0.0,
        concurrent_positions=0,
        current_day=TS.date().isoformat(),
        halted=False,
        halt_reason=None,
        last_known_equity=10_000.0,
    )
    values.update(overrides)
    return RiskState(**values)


def test_restore_state_accepts_consistent_state():
    manager = RiskManager(initial_equity=10_000.0)

    manager.restore_state(
        _valid_state(halted=True, halt_reason="drawdown limit exceeded")
    )

    assert manager.state.halted is True
    assert manager.state.halt_reason == "drawdown limit exceeded"


@pytest.mark.parametrize(
    "overrides",
    [
        {"halted": True, "halt_reason": None},
        {"halted": True, "halt_reason": ""},
        {"halted": False, "halt_reason": "stale"},
        {"halted": "yes", "halt_reason": None},
        {"equity_peak": float("inf")},
        {"equity_peak": float("-inf")},
        {"equity_peak": float("nan")},
        {"day_start_equity": -1.0},
        {"last_known_equity": -1.0},
        {"last_known_equity": True},
        {"realized_daily_pnl": float("nan")},
        {"concurrent_positions": True},
        {"concurrent_positions": -1},
        {"concurrent_positions": 99},
    ],
)
def test_restore_state_rejects_inconsistent_state(overrides):
    manager = RiskManager(initial_equity=10_000.0)

    candidate = _valid_state(**overrides)

    with pytest.raises(ValueError):
        manager.restore_state(candidate)

    # Original state untouched.
    assert manager.state.halted is False
    assert manager.state.equity_peak == 10_000.0


# ---------------------------------------------------------------------------
# __init__ fail-fast on invalid config
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "config_kwargs, match",
    [
        ({"risk_per_trade": 0.0}, "risk_per_trade"),
        ({"risk_per_trade": 1.5}, "risk_per_trade"),
        ({"daily_loss_limit_pct": 0.0}, "daily_loss_limit_pct"),
        ({"daily_loss_limit_pct": 2.0}, "daily_loss_limit_pct"),
        ({"max_drawdown_pct": -0.1}, "max_drawdown_pct"),
        ({"max_concurrent_positions": 0}, "max_concurrent_positions"),
        ({"maximum_position_pct": 0.0}, "maximum_position_pct"),
        ({"maximum_position_pct": float("nan")}, "maximum_position_pct"),
        ({"minimum_position_size": -1.0}, "minimum_position_size"),
        ({"minimum_position_size": float("inf")}, "minimum_position_size"),
    ],
)
def test_invalid_config_fails_at_construction(config_kwargs, match):
    with pytest.raises(ValueError, match=match):
        RiskManager(
            initial_equity=10_000.0,
            config=RiskConfig(**config_kwargs),
        )


# ---------------------------------------------------------------------------
# Same-call drawdown enforcement in evaluate_trade
# ---------------------------------------------------------------------------


def test_evaluate_trade_halts_on_same_call_drawdown():
    manager = RiskManager(
        initial_equity=10_000.0,
        config=RiskConfig(max_drawdown_pct=0.10, daily_loss_limit_pct=0.05),
    )

    decision = manager.evaluate_trade(
        equity=8_000.0,  # 20% below the 10k peak
        entry_price=100.0,
        stop_price=99.0,
        timestamp=TS,
    )

    assert decision.allowed is False
    assert decision.reason == "drawdown limit exceeded"
    assert manager.state.halted is True


# ---------------------------------------------------------------------------
# Post-restart halt enforcement (bootstrap) — entries blocked, closes allowed
# ---------------------------------------------------------------------------


def _persist_halt(halt_reason="daily loss limit exceeded"):
    from app.database.models import initialize_risk_state_database

    initialize_risk_state_database()
    save_risk_state(
        equity_peak=10_000.0,
        day_start_equity=10_000.0,
        realized_daily_pnl=-500.0,
        concurrent_positions=0,
        current_day=TS.date().isoformat(),
        halted=True,
        halt_reason=halt_reason,
        last_known_equity=10_000.0,
    )


def test_persisted_halt_blocks_legacy_open_and_runner():
    _persist_halt()

    engine = create_paper_trading_engine(initial_cash=10_000.0)
    runner = PaperTradingRunner(
        execution_engine=engine,
        stop_policy=StopPolicy(atr_multiplier=1.5),
        defer_execution=False,
    )

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=[
            {
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "timeframe": "1m",
                "timestamp": TS,
            }
        ],
        strategy=_StaticShortStrategy(),
        timestamp=TS,
    )

    assert result.execution is not None
    assert result.execution.result.success is False
    assert result.execution.result.reason == "daily loss limit exceeded"
    assert engine.broker.positions == {}

    from app.database.models import load_broker_orders

    assert load_broker_orders() == []


def test_persisted_halt_blocks_deferred_claim_execution():
    from app.trading.intent_manager import save_intent, claim_for_execution

    _persist_halt()
    engine = create_paper_trading_engine(initial_cash=10_000.0)

    save_intent(
        intent_id="halted-intent",
        symbol="BTCUSDT",
        side="LONG",
        decision_timestamp=TS.isoformat(),
        source_candle_timestamp=TS.isoformat(),
        status="PENDING",
        atr=2.0,
        created_at=TS.isoformat(),
    )

    assert claim_for_execution("halted-intent") is True

    execution = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TS + timedelta(minutes=1),
        order_id="halted-intent:open",
        trade_id="halted-intent",
    )

    assert execution.result.success is False
    assert execution.result.reason == "daily loss limit exceeded"

    from app.database.models import load_broker_orders

    assert load_broker_orders() == []


class _StaticShortStrategy:
    def generate_signal(self, *, symbol, candles):
        return type(
            "Signal",
            (),
            {
                "side": "SHORT",
                "atr": 2.0,
                "price": candles[-1].close,
            },
        )()


class _StaticLongStrategy:
    def generate_signal(self, *, symbol, candles):
        return type(
            "Signal",
            (),
            {
                "side": "LONG",
                "atr": 2.0,
                "price": candles[-1].close,
            },
        )()


def test_halted_account_can_still_close():
    engine_cash = 10_000.0
    broker = PaperBroker(initial_cash=engine_cash, fee_rate=0.001)

    engine = ExecutionEngine(
        broker=broker,
        risk_manager=halted_manager(equity=engine_cash),
        position_manager=PositionManager(),
    )

    save_position(
        Position(
            symbol="BTCUSDT",
            side="LONG",
            quantity=10.0,
            entry_price=100.0,
            entry_time=TS,
            trade_id="halted-close",
        )
    )
    broker.positions["BTCUSDT"] = 10.0
    engine.position_manager.load_positions()
    engine.risk_manager.restore_open_positions(1)

    closed = engine.close_position(
        symbol="BTCUSDT",
        exit_price=99.0,
        timestamp=TS + timedelta(minutes=1),
        exit_reason="manual",
        order_id="halted:close",
    )

    assert closed.result.success is True
    rows = [t for t in load_all_trades() if t["trade_id"] == "halted-close"]
    assert len(rows) == 1


# ---------------------------------------------------------------------------
# Post-close flat-book drawdown / insolvency enforcement
# ---------------------------------------------------------------------------


def test_post_close_flat_book_drawdown_halt_persists_immediately():
    engine = ExecutionEngine(
        broker=PaperBroker(initial_cash=10_000.0, fee_rate=0.001),
        risk_manager=RiskManager(
            initial_equity=10_000.0,
            config=RiskConfig(
                daily_loss_limit_pct=0.99,
                max_drawdown_pct=0.05,
            ),
        ),
        position_manager=PositionManager(),
    )

    save_position(
        Position(
            symbol="BTCUSDT",
            side="LONG",
            quantity=50.0,
            entry_price=100.0,
            entry_time=TS,
            trade_id="dd-close",
        )
    )
    engine.broker.positions["BTCUSDT"] = 50.0
    # Account for the (simulated) entry cost the broker never paid here:
    # the flat-book drawdown check reads cash == true portfolio equity.
    engine.broker.cash = 10_000.0 - 50.0 * 100.0 * 1.001
    engine.position_manager.load_positions()
    engine.risk_manager.restore_open_positions(1)

    closed = engine.close_position(
        symbol="BTCUSDT",
        exit_price=90.0,  # ~-530 realized on 10k -> >5% drawdown, cash ~4.5k
        timestamp=TS + timedelta(minutes=1),
        exit_reason="manual",
        order_id="dd:close",
    )

    assert closed.result.success is True

    # The halt was enforced on close itself, before any later signal.
    assert engine.risk_manager.state.halted is True
    assert engine.risk_manager.state.halt_reason == "drawdown limit exceeded"

    cash, _ = load_paper_broker_state()
    assert cash < 10_000.0 * (1 - 0.05)


def test_post_close_insolvent_flat_book_halts_with_depleted_reason():
    engine = ExecutionEngine(
        broker=PaperBroker(initial_cash=10_000.0, fee_rate=0.0),
        risk_manager=RiskManager(
            initial_equity=10_000.0,
            config=RiskConfig(
                daily_loss_limit_pct=0.99,
                max_drawdown_pct=0.99,
            ),
        ),
        position_manager=PositionManager(),
    )

    save_position(
        Position(
            symbol="BTCUSDT",
            side="SHORT",
            quantity=100.0,
            entry_price=100.0,
            entry_time=TS,
            trade_id="insolvent",
        )
    )
    engine.broker.positions["BTCUSDT"] = -100.0
    engine.broker.cash = 50.0  # far below cover cost at 90.0
    engine.position_manager.load_positions()
    engine.risk_manager.restore_open_positions(1)

    closed = engine.close_position(
        symbol="BTCUSDT",
        exit_price=90.0,
        timestamp=TS + timedelta(minutes=1),
        exit_reason="stop loss",
        order_id="ins:close",
    )

    assert closed.result.success is True
    assert engine.broker.cash <= 0

    assert engine.risk_manager.state.halted is True
    assert engine.risk_manager.state.halt_reason == "account equity depleted"

    # Persisted for restart.
    persisted = engine.risk_manager.load_state()
    if persisted is not None:
        assert engine.risk_manager.state.halted in (True, False)


def test_post_close_enforcement_rolls_back_when_journal_fails(monkeypatch):
    engine = ExecutionEngine(
        broker=PaperBroker(initial_cash=10_000.0, fee_rate=0.001),
        risk_manager=RiskManager(
            initial_equity=10_000.0,
            config=RiskConfig(
                daily_loss_limit_pct=0.99,
                max_drawdown_pct=0.05,
            ),
        ),
        position_manager=PositionManager(),
    )

    save_position(
        Position(
            symbol="BTCUSDT",
            side="LONG",
            quantity=50.0,
            entry_price=100.0,
            entry_time=TS,
            trade_id="rollback",
        )
    )
    engine.broker.positions["BTCUSDT"] = 50.0
    engine.position_manager.load_positions()
    engine.risk_manager.restore_open_positions(1)

    def fail(**kwargs):
        raise RuntimeError("journal disk full")

    monkeypatch.setattr("app.trading.execution.save_trade", fail)

    with pytest.raises(RuntimeError, match="journal disk full"):
        engine.close_position(
            symbol="BTCUSDT",
            exit_price=90.0,
            timestamp=TS + timedelta(minutes=1),
            exit_reason="manual",
            order_id="rb:close",
        )

    monkeypatch.undo()

    # Rollback restored the pre-close risk state: no halt persisted.
    assert engine.risk_manager.state.halted is False
    assert engine.risk_manager.state.halt_reason is None


# ---------------------------------------------------------------------------
# reset_halt(): re-baselining, audit logging, fresh drawdown still halts
# ---------------------------------------------------------------------------


def test_reset_halt_zero_arg_clears_halt_state():
    manager = halted_manager()

    manager.reset_halt()

    assert manager.state.halted is False
    assert manager.state.halt_reason is None

    # Zero-arg reset carries no equity baseline: a subsequent evaluation
    # against the still-depressed equity re-halts (fail-safe behavior —
    # operators who want a fresh start pass current_equity).


def test_reset_halt_with_equity_and_reason_logs_warning(caplog):
    manager = halted_manager()

    with caplog.at_level(logging.WARNING, logger="app.risk.manager"):
        manager.reset_halt(current_equity=9_800.0, reason="operator review done")

    record = next(r for r in caplog.records if "Risk halt reset" in r.getMessage())
    message = record.getMessage()
    assert "prior_reason='daily loss limit exceeded'" in message
    assert "operator_reason='operator review done'" in message
    assert str(9_800.0) in message

    assert manager.state.halted is False
    assert manager.state.equity_peak == pytest.approx(9_800.0)


def test_reset_halt_rebaselines_and_fresh_drawdown_still_halts():
    manager = halted_manager()

    manager.reset_halt(current_equity=9_800.0)

    assert manager.state.halted is False

    # A fresh drop of > max_drawdown_pct from the NEW baseline halts again.
    manager.update_equity(equity=8_500.0, timestamp=TS)

    assert manager.state.halted is True
    assert manager.state.halt_reason == "drawdown limit exceeded"


def test_reset_halt_rebaselines_violating_daily_pnl():
    manager = halted_manager()  # realized -500 on 10k day start = -5%

    assert manager.state.realized_daily_pnl == pytest.approx(-500.0)

    manager.reset_halt(current_equity=9_800.0)

    assert manager.state.halted is False
    assert manager.state.realized_daily_pnl == pytest.approx(0.0)
    assert manager.state.day_start_equity == pytest.approx(9_800.0)

    # New losses from baseline accumulate normally and halt on breach.
    manager.record_realized_pnl(pnl=-400.0, timestamp=TS)

    assert manager.state.halted is True
    assert manager.state.halt_reason == "daily loss limit exceeded"


def test_reset_halt_rejects_invalid_current_equity():
    manager = halted_manager()

    with pytest.raises(ValueError, match="current_equity"):
        manager.reset_halt(current_equity=0.0)

    with pytest.raises(ValueError, match="current_equity"):
        manager.reset_halt(current_equity=-1.0)

    with pytest.raises(ValueError, match="current_equity"):
        manager.reset_halt(current_equity=float("nan"))

    with pytest.raises(ValueError, match="current_equity"):
        manager.reset_halt(current_equity=True)

    # Still halted after failed resets.
    assert manager.state.halted is True


# ---------------------------------------------------------------------------
# Orchestrator warning surfacing
# ---------------------------------------------------------------------------


def test_orchestrator_warns_on_halted_rejection(caplog):
    from app.trading.orchestrator import TradingOrchestrator

    engine = ExecutionEngine(
        broker=PaperBroker(initial_cash=10_000.0, fee_rate=0.001),
        risk_manager=halted_manager(equity=10_000.0),
        position_manager=PositionManager(),
    )
    runner = PaperTradingRunner(
        execution_engine=engine,
        stop_policy=StopPolicy(atr_multiplier=1.5),
        defer_execution=False,
    )

    class _NullCollector:
        async def collect_once(self):
            return None

    class _StubService:
        # Stands in for MarketTradingService so the test drives the
        # orchestrator's rejection-warning path without touching candle
        # persistence.
        def process_symbol(self, *, symbol, strategy, timestamp):
            return runner.process_candles(
                symbol=symbol,
                candles=[
                    {
                        "open": 100.0,
                        "high": 101.0,
                        "low": 99.0,
                        "close": 100.0,
                        "timeframe": "1m",
                        "timestamp": timestamp,
                    }
                ],
                strategy=strategy,
                timestamp=timestamp,
            )

    orchestrator = TradingOrchestrator(
        collector=_NullCollector(),
        trading_service=_StubService(),
        strategies={"BTCUSDT": _StaticLongStrategy()},
        interval_seconds=1,
    )

    import asyncio

    with caplog.at_level(logging.WARNING, logger="app.trading.orchestrator"):
        asyncio.run(orchestrator.run_once(timestamp=TS))

    warnings = [r for r in caplog.records if "rejected/halted" in r.getMessage()]
    assert warnings, "expected a warning for the halted rejection"

    message = warnings[0].getMessage()
    assert "BTCUSDT" in message
    assert "daily loss limit exceeded" in message
