from __future__ import annotations

from datetime import timedelta

from app.config.settings import parse_timeframe
from app.risk.manager import RiskManager
from app.risk.models import RiskConfig
from app.trading.broker import PaperBroker
from app.trading.execution import ExecutionEngine
from app.trading.position_manager import PositionManager
from app.trading.price_provider import (
    DatabaseMarkPriceProvider,
    MarkPriceProvider,
    timeframe_delta,
)


def create_paper_trading_engine(
    *,
    initial_cash: float,
    fee_rate: float = 0.001,
    slippage_bps: float = 0.0,
    risk_config: RiskConfig | None = None,
    mark_price_provider: MarkPriceProvider | None = None,
    max_mark_age: timedelta | None = None,
    timeframe: str = "1m",
) -> ExecutionEngine:
    """
    Create the paper-trading engine stack (broker, risk manager,
    position manager, execution engine).

    Restored-holdings semantics: persisted PositionManager positions are
    restored as-is even when no persisted broker state exists (the
    broker then starts flat). A close is refused while the broker
    holding for that symbol disagrees with its PositionManager record
    (ExecutionEngine's same-symbol exit check), and NEW ENTRIES are
    rejected by ExecutionEngine's pre-entry holdings-consistency check
    until broker and PositionManager holdings agree again. Bootstrap
    never reconstructs broker holdings or invents cash/account state
    to force agreement. Bootstrap itself performs no
    holdings-consistency check: startup crash-state reconciliation
    belongs to reconcile_trading_state(), and pre-entry consistency is
    enforced in ExecutionEngine.open_position().

    The default ``max_mark_age`` is exactly one configured candle
    timeframe (the effective provider's timeframe, ``"1m"`` by default):
    a mark is accepted only if its candle closed within the last
    timeframe at evaluation time. The orchestrator collects fresh
    candles before every cycle, so the latest closed candle is
    normally younger than one timeframe; anything older indicates a
    stalled collector and entries fail closed.
    """
    if initial_cash <= 0:
        raise ValueError(
            "initial_cash must be greater than zero"
        )
    effective_timeframe = parse_timeframe(timeframe)

    broker = PaperBroker(
        initial_cash=initial_cash,
        fee_rate=fee_rate,
        slippage_bps=slippage_bps,
    )

    broker.load_state()

    risk_manager = RiskManager(
        initial_equity=initial_cash,
        config=risk_config or RiskConfig(),
    )

    risk_manager.load_state()

    position_manager = PositionManager()
    position_manager.load_positions()

    risk_manager.restore_open_positions(
        position_manager.position_count()
    )

    effective_mark_price_provider = (
        mark_price_provider
        if mark_price_provider is not None
        else DatabaseMarkPriceProvider(timeframe=effective_timeframe)
    )
    effective_max_mark_age = (
        max_mark_age
        if max_mark_age is not None
        else timeframe_delta(
            getattr(effective_mark_price_provider, "timeframe", "1m")
        )
    )

    return ExecutionEngine(
        broker=broker,
        risk_manager=risk_manager,
        position_manager=position_manager,
        mark_price_provider=effective_mark_price_provider,
        max_mark_age=effective_max_mark_age,
    )