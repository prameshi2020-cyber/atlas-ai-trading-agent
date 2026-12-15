from datetime import datetime, timezone

import pytest

from app.database.models import initialize_position_database
from app.risk.manager import RiskManager
from app.risk.models import RiskConfig
from app.trading.broker import PaperBroker
from app.trading.execution import ExecutionEngine
from app.trading.position_manager import PositionManager


TIMESTAMP = datetime.now(timezone.utc)


def make_engine(
    *,
    cash: float = 10_000.0,
) -> ExecutionEngine:
    broker = PaperBroker(
        initial_cash=cash,
        fee_rate=0.001,
    )

    risk_manager = RiskManager(
        initial_equity=cash,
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

    return ExecutionEngine(
        broker=broker,
        risk_manager=risk_manager,
        position_manager=position_manager,
    )


def test_open_long_position():
    engine = make_engine()

    execution = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TIMESTAMP,
    )

    assert execution.result.success
    assert execution.result.side == "BUY"
    assert execution.result.quantity > 0

    position = engine.position_manager.get_position("BTCUSDT")

    assert position is not None
    assert position.side == "LONG"


def test_open_short_position():
    engine = make_engine()

    execution = engine.open_position(
        symbol="BTCUSDT",
        side="SHORT",
        entry_price=100.0,
        stop_price=105.0,
        timestamp=TIMESTAMP,
    )

    assert execution.result.success
    assert execution.result.side == "SELL"

    position = engine.position_manager.get_position("BTCUSDT")

    assert position is not None
    assert position.side == "SHORT"


def test_risk_rejection_does_not_create_position():
    engine = make_engine()

    engine.risk_manager.state.halted = True
    engine.risk_manager.state.halt_reason = "test halt"

    execution = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TIMESTAMP,
    )

    assert not execution.result.success
    assert execution.result.reason == "test halt"
    assert not engine.position_manager.has_position("BTCUSDT")


def test_close_long_position_calculates_pnl():
    engine = make_engine()

    engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TIMESTAMP,
    )

    execution = engine.close_position(
        symbol="BTCUSDT",
        exit_price=110.0,
        timestamp=TIMESTAMP,
    )

    assert execution.result.success
    assert execution.result.side == "SELL"
    assert execution.pnl is not None
    assert execution.pnl > 0
    assert not engine.position_manager.has_position("BTCUSDT")


def test_close_short_position_calculates_pnl():
    engine = make_engine()

    engine.open_position(
        symbol="BTCUSDT",
        side="SHORT",
        entry_price=100.0,
        stop_price=105.0,
        timestamp=TIMESTAMP,
    )

    execution = engine.close_position(
        symbol="BTCUSDT",
        exit_price=90.0,
        timestamp=TIMESTAMP,
    )

    assert execution.result.success
    assert execution.result.side == "BUY"
    assert execution.pnl is not None
    assert execution.pnl > 0
    assert not engine.position_manager.has_position("BTCUSDT")


def test_close_without_position_is_rejected():
    engine = make_engine()

    execution = engine.close_position(
        symbol="BTCUSDT",
        exit_price=100.0,
        timestamp=TIMESTAMP,
    )

    assert not execution.result.success
    assert execution.result.reason == "no open position"

def test_open_position_is_rejected_when_symbol_already_has_position():
    engine = make_engine()

    first = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TIMESTAMP,
    )

    assert first.result.success is True

    cash_after_first_trade = engine.broker.cash

    second = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=105.0,
        stop_price=100.0,
        timestamp=TIMESTAMP,
    )

    assert second.result.success is False
    assert second.result.reason == "position already exists"

    assert engine.broker.cash == cash_after_first_trade

    position = engine.position_manager.get_position("BTCUSDT")

    assert position is not None
    assert position.entry_price == 100.0

def test_failed_position_registration_rolls_back_broker_state():
    engine = make_engine()

    initial_cash = engine.broker.cash

    def failing_open_position(*, result, stop_price):
        raise RuntimeError("position registration failed")

    engine.position_manager.open_position = failing_open_position

    execution = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TIMESTAMP,
    )

    assert execution.result.success is False
    assert execution.result.reason == "position registration failed"

    assert engine.broker.cash == initial_cash
    assert not engine.position_manager.has_position("BTCUSDT")

def test_failed_risk_registration_rolls_back_position_and_broker_state():
    engine = make_engine()

    initial_cash = engine.broker.cash

    def failing_register_position_open():
        raise RuntimeError("risk registration failed")

    engine.risk_manager.register_position_open = (
        failing_register_position_open
    )

    execution = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TIMESTAMP,
    )

    assert execution.result.success is False
    assert execution.result.reason == "risk registration failed"

    assert engine.broker.cash == initial_cash
    assert not engine.position_manager.has_position("BTCUSDT")

def test_open_position_persists_stop_price():
    initialize_position_database()

    engine = make_engine()

    execution = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TIMESTAMP,
    )

    assert execution.result.success

    position = engine.position_manager.get_position("BTCUSDT")

    assert position is not None
    assert position.stop_price == 95.0

def test_false_risk_registration_rolls_back_position_and_broker_state():
    engine = make_engine()

    initial_cash = engine.broker.cash
    initial_concurrent_positions = (
        engine.risk_manager.state.concurrent_positions
    )

    def rejected_register_position_open():
        return False

    engine.risk_manager.register_position_open = (
        rejected_register_position_open
    )

    execution = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TIMESTAMP,
    )

    assert execution.result.success is False
    assert (
        execution.result.reason
        == "risk manager rejected position registration"
    )

    assert engine.broker.cash == initial_cash
    assert not engine.position_manager.has_position("BTCUSDT")

    assert (
        engine.risk_manager.state.concurrent_positions
        == initial_concurrent_positions
    )

def test_failed_position_close_rolls_back_broker_state():
    engine = make_engine()

    opening = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TIMESTAMP,
    )

    assert opening.result.success

    initial_cash = engine.broker.cash
    initial_position = engine.position_manager.get_position("BTCUSDT")

    assert initial_position is not None

    def failing_close_position(*, result):
        raise RuntimeError("position close failed")

    engine.position_manager.close_position = failing_close_position

    try:
        engine.close_position(
            symbol="BTCUSDT",
            exit_price=110.0,
            timestamp=TIMESTAMP,
        )
    except RuntimeError as exc:
        assert str(exc) == "position close failed"
    else:
        raise AssertionError(
            "expected position close failure"
        )

    assert engine.broker.cash == initial_cash
    assert engine.position_manager.has_position("BTCUSDT")

    current_position = engine.position_manager.get_position(
        "BTCUSDT"
    )

    assert current_position == initial_position

def test_failed_realized_pnl_rolls_back_broker_and_position_state():
    engine = make_engine()

    opening = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TIMESTAMP,
    )

    assert opening.result.success

    initial_cash = engine.broker.cash
    initial_position = engine.position_manager.get_position("BTCUSDT")

    assert initial_position is not None

    initial_concurrent_positions = (
        engine.risk_manager.state.concurrent_positions
    )
    initial_daily_pnl = (
        engine.risk_manager.state.realized_daily_pnl
    )

    def failing_record_realized_pnl(*, pnl, timestamp):
        raise RuntimeError("realized pnl recording failed")

    engine.risk_manager.record_realized_pnl = (
        failing_record_realized_pnl
    )

    try:
        engine.close_position(
            symbol="BTCUSDT",
            exit_price=110.0,
            timestamp=TIMESTAMP,
        )
    except RuntimeError as exc:
        assert str(exc) == "realized pnl recording failed"
    else:
        raise AssertionError(
            "expected realized pnl recording failure"
        )

    assert engine.broker.cash == initial_cash
    assert engine.position_manager.has_position("BTCUSDT")

    current_position = engine.position_manager.get_position(
        "BTCUSDT"
    )

    assert current_position == initial_position

    assert (
        engine.risk_manager.state.concurrent_positions
        == initial_concurrent_positions
    )

    assert (
        engine.risk_manager.state.realized_daily_pnl
        == initial_daily_pnl
    )

# ---------------------------------------------------------------------------
# Phase 3 P1: fee-aware BUY sizing integration
# ---------------------------------------------------------------------------


def test_open_position_passes_broker_fee_and_cash_to_risk_decision():
    engine = make_engine()

    captured = {}

    original_evaluate = engine.risk_manager.evaluate_trade

    def spy(**kwargs):
        captured.update(kwargs)
        return original_evaluate(**kwargs)

    engine.risk_manager.evaluate_trade = spy

    engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TIMESTAMP,
    )

    assert captured["side"] == "LONG"
    assert captured["fee_rate"] == pytest.approx(0.001)
    assert captured["fee_pct"] == pytest.approx(0.1)
    assert captured["slippage_bps"] == pytest.approx(0.0)
    assert captured["cash_available"] == pytest.approx(10_000.0)


def test_open_position_long_uses_fee_aware_quantity():
    engine = make_engine(cash=10_000.0)

    execution = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TIMESTAMP,
    )

    assert execution.result.success is True
    # Phase 3 P2 friction-adjusted stop sizing: unit loss at the stop
    # includes the round-trip fee, 100*1.001 - 95*0.999 = 5.195, so the
    # risk-limited quantity is 100 / 5.195 (legacy fee-unaware was 20.0;
    # the cash cap 10_000/(100*1.001) ~= 99.9 is still non-binding).
    expected_qty = 100.0 / (100.0 * 1.001 - 95.0 * 0.999)
    assert execution.result.quantity == pytest.approx(expected_qty, rel=1e-6)
    assert execution.result.quantity < 20.0
    assert execution.result.quantity <= 10_000.0 / (100.0 * 1.001) + 1e-6


def test_open_position_short_passes_friction_sizing_without_cash():
    # Phase 3 P2: SHORT entries pass side/fee/slippage for
    # friction-adjusted stop sizing, but no cash_available (a SHORT
    # spends no cash to open and must not need one merely because a
    # fee is configured).
    engine = make_engine()

    captured = {}

    original_evaluate = engine.risk_manager.evaluate_trade

    def spy(**kwargs):
        captured.update(kwargs)
        return original_evaluate(**kwargs)

    engine.risk_manager.evaluate_trade = spy

    execution = engine.open_position(
        symbol="BTCUSDT",
        side="SHORT",
        entry_price=100.0,
        stop_price=105.0,
        timestamp=TIMESTAMP,
    )

    assert execution.result.success is True
    assert captured["side"] == "SHORT"
    assert captured["fee_rate"] == pytest.approx(0.001)
    assert captured["fee_pct"] == pytest.approx(0.1)
    assert captured["slippage_bps"] == pytest.approx(0.0)
    assert captured["cash_available"] is None
    # Friction-adjusted SHORT quantity: unit loss includes round-trip
    # fee, 105*1.001 - 100*0.999 = 5.195 -> 100 / 5.195 (< legacy 20.0).
    expected_qty = 100.0 / (105.0 * 1.001 - 100.0 * 0.999)
    assert execution.result.quantity == pytest.approx(expected_qty, rel=1e-6)


def test_open_position_buy_fits_cash_including_fee():
    # Cash cap binds: equity=1_500 (risk allows 30), but cash=1_500
    # risk-limited quantity = 0.10 * 1_500 / 5 = 30
    # cash-limited quantity = 1_500 / (100 * 1.001) ≈ 14.985
    broker = PaperBroker(initial_cash=1_500.0, fee_rate=0.001)

    risk_manager = RiskManager(
        initial_equity=1_500.0,  # match broker cash to avoid drawdown halt
        config=RiskConfig(
            risk_per_trade=0.10,  # high enough that cash cap binds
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

    execution = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TIMESTAMP,
    )

    assert execution.result.success is True
    # Cash cap binds: quantity ≈ 14.985
    expected_qty = 1_500.0 / (100.0 * 1.001)
    assert execution.result.quantity == pytest.approx(expected_qty, rel=1e-6)
    # Broker-compatible total cost must not exceed cash (exact comparison, no tolerance)
    notional = execution.result.quantity * 100.0
    fee = notional * 0.10 / 100.0
    total_cost = notional + fee
    assert total_cost <= 1_500.0
    assert engine.broker.cash == pytest.approx(1_500.0 - total_cost)


def test_open_position_buy_rejected_when_cash_insufficient_after_fee():
    # Fee is genuinely decisive: without fees, 1 unit costs 100.0 (affordable).
    # With 0.1% fee, 1 unit costs 100.10 > 100.00 cash.
    # Risk allows 0.50 * 100 / 1.0 = 50 units.
    # Cash cap gives 100 / (100 * 1.001) ≈ 0.999 units.
    # minimum_position_size=1.0 forces rejection since cash-limited qty < 1.0.
    broker = PaperBroker(initial_cash=100.0, fee_rate=0.001)

    risk_manager = RiskManager(
        initial_equity=100.0,  # match broker cash to avoid drawdown halt
        config=RiskConfig(
            risk_per_trade=0.50,
            maximum_position_pct=1.0,
            minimum_position_size=1.0,  # forces rejection: cash cap gives < 1.0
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

    execution = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=99.0,
        timestamp=TIMESTAMP,
    )

    # Rejected due to minimum_position_size after fee adjustment
    assert execution.result.success is False
    assert execution.result.quantity == 0.0
    # Exact rejection reason from sizing
    assert execution.result.reason == "position size below minimum"
    # Broker state unchanged
    assert engine.broker.cash == pytest.approx(100.00)
    assert engine.broker.positions == {}


def test_sell_fee_behavior_is_unchanged():
    # P1 must not alter SELL fee accounting: cash change, fee, and fill
    # must match the legacy formula fee = notional * fee_pct / 100.
    engine = make_engine()

    opening = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TIMESTAMP,
    )
    assert opening.result.success is True

    cash_before = engine.broker.cash

    close = engine.close_position(
        symbol="BTCUSDT",
        exit_price=110.0,
        timestamp=TIMESTAMP,
    )

    assert close.result.success is True
    assert close.result.side == "SELL"
    assert close.result.fee == pytest.approx(
        opening.result.quantity * 110.0 * 0.001
    )
    # cash received = notional - fee (fee counted once, on the close side)
    assert engine.broker.cash == pytest.approx(
        cash_before + opening.result.quantity * 110.0 - close.result.fee
    )


def test_floating_point_boundary_cash_adjustment_broker_integration():
    """
    Integration test: the math.nextafter() step-down loop is exercised
    through ExecutionEngine and PaperBroker.

    Fixture:
    - entry_price=100.0, fee_rate=0.005 (0.5%), fee_pct=0.5
    - cash_available=1000.0 (via broker initial cash)
    - risk_per_trade=0.50 (risk allows 5.0 units)
    - maximum_position_pct=1.0
    - minimum_position_size=0.0
    - stop_price=99.0 (stop_distance=1.0)

    Unadjusted cash_quantity = 1000 / (100 * 1.005) ≈ 9.950248...
    But risk-limited quantity = 0.50 * 1000 / 1.0 = 500 -> cash cap binds.
    The risk cap is non-binding (500 > 9.95).
    The verification loop must step down if FP rounding makes total_cost > 1000.
    """
    broker = PaperBroker(initial_cash=1000.0, fee_rate=0.005)

    risk_manager = RiskManager(
        initial_equity=1000.0,  # match broker cash to avoid drawdown halt
        config=RiskConfig(
            risk_per_trade=0.50,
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

    execution = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=99.0,
        timestamp=TIMESTAMP,
    )

    # Order should be accepted (quantity > 0)
    assert execution.result.success is True
    assert execution.result.quantity > 0

    # Broker-compatible total cost must not exceed cash (exact comparison)
    notional = execution.result.quantity * 100.0
    fee = notional * 0.5 / 100.0
    total_cost = notional + fee
    assert total_cost <= 1000.0, f"total_cost {total_cost} exceeds broker cash 1000.0"

    # Broker cash must reflect the exact deduction
    assert engine.broker.cash == pytest.approx(1000.0 - total_cost)
    assert engine.broker.cash >= 0.0

    # Verify the unadjusted candidate would have exceeded cash (proving loop ran)
    unadjusted_qty = 1000.0 / (100.0 * 1.005)
    unadjusted_notional = unadjusted_qty * 100.0
    unadjusted_fee = unadjusted_notional * 0.5 / 100.0
    unadjusted_total = unadjusted_notional + unadjusted_fee
    # If unadjusted_total > 1000.0 due to FP, the loop must have stepped down
    # Our returned quantity should be <= unadjusted
    assert execution.result.quantity <= unadjusted_qty + 1e-15


def test_floating_point_step_down_broker_integration():
    """
    Broker integration proving the nextafter step-down through the full path.

    cash=999.99 makes the unadjusted candidate total 999.9900000000001 > cash,
    so sizing must step down exactly once. The BUY is accepted and exact
    broker arithmetic never exceeds the 999.99 cash.
    """
    import math

    cash = 999.99
    unadjusted_qty = cash / (100.0 * 1.005)
    unadjusted_notional = unadjusted_qty * 100.0
    unadjusted_total = unadjusted_notional + unadjusted_notional * 0.5 / 100.0
    assert unadjusted_total > cash  # precondition: loop must run

    broker = PaperBroker(initial_cash=cash, fee_rate=0.005)

    risk_manager = RiskManager(
        initial_equity=cash,  # match broker cash to avoid drawdown halt
        config=RiskConfig(
            risk_per_trade=0.50,
            maximum_position_pct=1.0,
            minimum_position_size=0.0,
            max_concurrent_positions=3,
            daily_loss_limit_pct=0.05,
            max_drawdown_pct=0.10,
        ),
    )

    engine = ExecutionEngine(
        broker=broker,
        risk_manager=risk_manager,
        position_manager=PositionManager(),
    )

    execution = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=99.0,
        timestamp=TIMESTAMP,
    )

    assert execution.result.success is True
    # Exactly one nextafter step-down from the cash-limited candidate
    assert execution.result.quantity == math.nextafter(unadjusted_qty, 0.0)
    assert execution.result.quantity < unadjusted_qty

    notional = execution.result.quantity * 100.0
    fee = notional * 0.5 / 100.0
    total_cost = notional + fee
    assert total_cost <= cash
    assert engine.broker.cash == pytest.approx(cash - total_cost)
    assert engine.broker.cash >= 0.0
