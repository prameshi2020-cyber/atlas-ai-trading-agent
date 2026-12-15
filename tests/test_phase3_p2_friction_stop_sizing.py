"""Phase 3 P2: friction-adjusted stop-loss position sizing.

Covers zero-friction legacy parity, friction-adjusted quantity being
strictly below the friction-unaware quantity, realized stop-loss
loss (through ExecutionEngine + PaperBroker, fees and slippage
included) never exceeding ``equity * risk_per_trade`` for both LONG
and SHORT, and the post-cap ``minimum_position_size`` check.
"""

from datetime import datetime, timedelta, timezone

import pytest

from app.risk.manager import RiskManager
from app.risk.models import RiskConfig
from app.risk.sizing import (
    calculate_friction_adjusted_stop_quantity,
    calculate_position_size,
)
from app.trading.broker import PaperBroker
from app.trading.execution import ExecutionEngine
from app.trading.position_manager import PositionManager

TS = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
TS_CLOSE = TS + timedelta(minutes=1)

EQUITY = 10_000.0
RISK_PER_TRADE = 0.01
RISK_AMOUNT = EQUITY * RISK_PER_TRADE  # 100.0
FEE_RATE = 0.001
SLIPPAGE_BPS = 50.0


def _cash_for(side: str):
    return EQUITY if side == "LONG" else None


def _size(side, stop_price, *, fee_rate=0.0, fee_pct=None, slippage_bps=0.0,
          minimum_position_size=0.0, cash_available="AUTO"):
    if cash_available == "AUTO":
        cash_available = _cash_for(side)
    return calculate_position_size(
        equity=EQUITY,
        entry_price=100.0,
        stop_price=stop_price,
        risk_per_trade=RISK_PER_TRADE,
        maximum_position_pct=1.0,
        minimum_position_size=minimum_position_size,
        fee_rate=fee_rate,
        fee_pct=fee_pct,
        cash_available=cash_available,
        slippage_bps=slippage_bps,
        side=side,
    )


def _make_engine():
    broker = PaperBroker(
        initial_cash=EQUITY,
        fee_rate=FEE_RATE,
        slippage_bps=SLIPPAGE_BPS,
    )
    risk_manager = RiskManager(
        initial_equity=EQUITY,
        config=RiskConfig(
            risk_per_trade=RISK_PER_TRADE,
            maximum_position_pct=1.0,
            minimum_position_size=0.0,
            max_concurrent_positions=3,
            daily_loss_limit_pct=0.10,
            max_drawdown_pct=0.20,
        ),
    )
    return ExecutionEngine(
        broker=broker,
        risk_manager=risk_manager,
        position_manager=PositionManager(),
    )


def _open_and_close_at_stop(side, stop_price):
    """Open via ExecutionEngine, close at exactly stop_price, return (qty, realized_loss)."""
    engine = _make_engine()

    opened = engine.open_position(
        symbol="BTCUSDT",
        side=side,
        entry_price=100.0,
        stop_price=stop_price,
        timestamp=TS,
    )
    assert opened.result.success is True, opened.result.reason

    closed = engine.close_position(
        symbol="BTCUSDT",
        exit_price=stop_price,
        timestamp=TS_CLOSE,
    )
    assert closed.result.success is True, closed.result.reason

    # Broker cash is ground truth: starting cash minus ending cash is
    # the realized loss including every fee and slippage fill.
    realized_loss = EQUITY - engine.broker.cash
    return opened.result.quantity, realized_loss


# --- 1. Zero-friction exact parity -------------------------------------------


@pytest.mark.parametrize(
    "side, stop_price",
    [("LONG", 95.0), ("SHORT", 105.0)],
)
def test_zero_fee_zero_slippage_exact_parity(side, stop_price):
    legacy = _size(side, stop_price)  # fee_rate=0, slippage_bps=0, explicit side
    explicit_zero = _size(
        side, stop_price, fee_rate=0.0, fee_pct=0.0, slippage_bps=0.0
    )

    # Exact tuple equality: the zero-friction path is the legacy
    # risk_amount / abs(entry - stop) calculation, untouched.
    assert legacy == explicit_zero
    assert legacy[0] == pytest.approx(20.0)  # 100 / 5.0
    assert legacy[1] == pytest.approx(RISK_AMOUNT)

    if side == "LONG":
        # Omitting side defaults to "LONG" (backward compatibility).
        defaulted = calculate_position_size(
            equity=EQUITY,
            entry_price=100.0,
            stop_price=stop_price,
            risk_per_trade=RISK_PER_TRADE,
            maximum_position_pct=1.0,
            cash_available=EQUITY,
        )
        assert defaulted == legacy


# --- 2. Friction-adjusted quantity strictly below unaware ----------------------


@pytest.mark.parametrize(
    "side, stop_price",
    [("LONG", 95.0), ("SHORT", 105.0)],
)
def test_friction_adjusted_quantity_strictly_below_unaware(side, stop_price):
    unaware_qty, _, _ = _size(side, stop_price)

    adjusted_qty, risk_amount, _ = _size(
        side,
        stop_price,
        fee_rate=FEE_RATE,
        fee_pct=0.1,
        slippage_bps=SLIPPAGE_BPS,
    )

    helper_qty, helper_risk, unit_loss = calculate_friction_adjusted_stop_quantity(
        equity=EQUITY,
        entry_price=100.0,
        stop_price=stop_price,
        risk_per_trade=RISK_PER_TRADE,
        side=side,
        fee_rate=FEE_RATE,
        slippage_bps=SLIPPAGE_BPS,
    )

    # Caps are non-binding here, so the risk-limited quantity is the
    # friction-adjusted one exactly.
    assert adjusted_qty == pytest.approx(helper_qty)
    assert risk_amount == pytest.approx(helper_risk)
    assert adjusted_qty <= unaware_qty
    assert adjusted_qty < unaware_qty
    assert unit_loss > abs(100.0 - stop_price)


def test_long_fee_requires_cash_but_short_does_not():
    with pytest.raises(ValueError, match="cash_available"):
        _size("LONG", 95.0, fee_rate=FEE_RATE, cash_available=None)

    short_qty, _, _ = _size(
        "SHORT", 105.0, fee_rate=FEE_RATE, slippage_bps=SLIPPAGE_BPS,
        cash_available=None,
    )
    assert short_qty > 0.0


def test_invalid_side_rejected():
    with pytest.raises(ValueError, match="side must be LONG or SHORT"):
        _size("FLAT", 95.0)
    with pytest.raises(ValueError, match="side must be LONG or SHORT"):
        calculate_position_size(
            equity=EQUITY,
            entry_price=100.0,
            stop_price=95.0,
            risk_per_trade=RISK_PER_TRADE,
            side=123,  # type: ignore[arg-type]
        )


# --- 3. Realized stop-loss within risk budget (ExecutionEngine) ----------------


def test_execution_long_stop_loss_within_risk_budget():
    qty, realized_loss = _open_and_close_at_stop("LONG", 95.0)

    # The friction-unaware quantity (20) would have lost
    # 20 * unit_loss ~= 123.40 > risk budget at this stop.
    _, _, unit_loss = calculate_friction_adjusted_stop_quantity(
        equity=EQUITY, entry_price=100.0, stop_price=95.0,
        risk_per_trade=RISK_PER_TRADE, side="LONG",
        fee_rate=FEE_RATE, slippage_bps=SLIPPAGE_BPS,
    )
    assert 20.0 * unit_loss > RISK_AMOUNT

    assert qty < 20.0
    assert realized_loss > 0.0
    assert realized_loss <= RISK_AMOUNT + 1e-6
    assert realized_loss == pytest.approx(RISK_AMOUNT, rel=1e-6)


def test_execution_short_stop_loss_within_risk_budget():
    qty, realized_loss = _open_and_close_at_stop("SHORT", 105.0)

    _, _, unit_loss = calculate_friction_adjusted_stop_quantity(
        equity=EQUITY, entry_price=100.0, stop_price=105.0,
        risk_per_trade=RISK_PER_TRADE, side="SHORT",
        fee_rate=FEE_RATE, slippage_bps=SLIPPAGE_BPS,
    )
    assert 20.0 * unit_loss > RISK_AMOUNT

    assert qty < 20.0
    assert realized_loss > 0.0
    assert realized_loss <= RISK_AMOUNT + 1e-6
    assert realized_loss == pytest.approx(RISK_AMOUNT, rel=1e-6)


# --- 4. Minimum position size post-check ---------------------------------------


@pytest.mark.parametrize(
    "side, stop_price",
    [("LONG", 99.0), ("SHORT", 101.0)],
)
def test_minimum_position_size_checked_after_friction_reduction(side, stop_price):
    # Friction-unaware quantity is 100 (risk 100 / distance 1), well
    # above minimum 50 — accepted.
    control_qty, _, control_notional = _size(
        side, stop_price, minimum_position_size=50.0
    )
    assert control_qty == pytest.approx(100.0)
    assert control_notional > 0.0

    # Friction-adjusted quantity (~45.6 LONG / ~45.3 SHORT) falls below
    # the same minimum purely because of the friction-adjusted stop
    # reduction -> post-cap check rejects to zero.
    helper_qty, _, _ = calculate_friction_adjusted_stop_quantity(
        equity=EQUITY, entry_price=100.0, stop_price=stop_price,
        risk_per_trade=RISK_PER_TRADE, side=side,
        fee_rate=FEE_RATE, slippage_bps=SLIPPAGE_BPS,
    )
    assert 0.0 < helper_qty < 50.0

    qty, risk_amount, notional = _size(
        side,
        stop_price,
        fee_rate=FEE_RATE,
        fee_pct=0.1,
        slippage_bps=SLIPPAGE_BPS,
        minimum_position_size=50.0,
    )
    assert qty == 0.0
    assert notional == 0.0
    assert risk_amount == pytest.approx(RISK_AMOUNT)


# --- 5. RiskManager side forwarding --------------------------------------------


def test_manager_forwards_side_for_short_friction_sizing():
    manager = RiskManager(
        initial_equity=EQUITY,
        config=RiskConfig(
            risk_per_trade=RISK_PER_TRADE,
            maximum_position_pct=1.0,
            minimum_position_size=0.0,
            max_concurrent_positions=3,
            daily_loss_limit_pct=0.10,
            max_drawdown_pct=0.20,
        ),
    )

    # SHORT with fees/slippage and no cash: approved at the
    # friction-adjusted quantity.
    decision = manager.evaluate_trade(
        equity=EQUITY,
        entry_price=100.0,
        stop_price=105.0,
        timestamp=TS,
        fee_rate=FEE_RATE,
        fee_pct=0.1,
        cash_available=None,
        slippage_bps=SLIPPAGE_BPS,
        side="SHORT",
    )
    helper_qty, _, _ = calculate_friction_adjusted_stop_quantity(
        equity=EQUITY, entry_price=100.0, stop_price=105.0,
        risk_per_trade=RISK_PER_TRADE, side="SHORT",
        fee_rate=FEE_RATE, slippage_bps=SLIPPAGE_BPS,
    )
    assert decision.allowed is True
    assert decision.quantity == pytest.approx(helper_qty)

    # The same fee-bearing request as LONG without cash is denied by
    # sizing (cash_available required) and surfaced as a denial reason.
    denied = manager.evaluate_trade(
        equity=EQUITY,
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TS,
        fee_rate=FEE_RATE,
        fee_pct=0.1,
        cash_available=None,
        slippage_bps=SLIPPAGE_BPS,
        side="LONG",
    )
    assert denied.allowed is False
    assert "cash_available" in denied.reason
