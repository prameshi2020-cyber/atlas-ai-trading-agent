from datetime import datetime, timezone
import pytest

from app.risk.manager import RiskManager
from app.risk.models import RiskConfig
from app.risk.sizing import calculate_position_size
from app.trading.broker import PaperBroker
from app.trading.execution import ExecutionEngine
from app.trading.position_manager import PositionManager


TS = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def test_zero_fee_preserves_legacy_sizing():
    qty_with_zero_fee, risk_amt, notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=95.0,
        risk_per_trade=0.01,
        maximum_position_pct=0.50,
        minimum_position_size=0.0,
        fee_rate=0.0,
        fee_pct=None,
        cash_available=10_000.0,
    )
    qty_legacy, legacy_risk, legacy_notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=95.0,
        risk_per_trade=0.01,
        maximum_position_pct=0.50,
        minimum_position_size=0.0,
    )

    assert qty_with_zero_fee == pytest.approx(qty_legacy)
    assert risk_amt == pytest.approx(legacy_risk)
    assert notional == pytest.approx(legacy_notional)


def test_buy_notional_plus_fee_never_exceeds_cash():
    cash = 1_000.0
    price = 100.0
    fee_pct = 0.5

    qty, _, notional = calculate_position_size(
        equity=10_000.0,
        entry_price=price,
        stop_price=99.0,
        risk_per_trade=0.20,
        maximum_position_pct=1.0,
        minimum_position_size=0.0,
        fee_rate=0.005,
        fee_pct=fee_pct,
        cash_available=cash,
    )

    fee = notional * fee_pct / 100.0
    assert qty > 0.0
    assert notional + fee <= cash


def test_float_rounding_steps_down_safely():
    cash = 999.99
    price = 100.0
    fee_pct = 0.5
    fee_rate = 0.005

    qty_no_fee, _, _ = calculate_position_size(
        equity=cash,
        entry_price=price,
        stop_price=99.0,
        risk_per_trade=0.50,
        maximum_position_pct=1.0,
        minimum_position_size=0.0,
        fee_rate=0.0,
        fee_pct=0.0,
        cash_available=cash,
    )
    qty_with_fee, _, notional = calculate_position_size(
        equity=cash,
        entry_price=price,
        stop_price=99.0,
        risk_per_trade=0.50,
        maximum_position_pct=1.0,
        minimum_position_size=0.0,
        fee_rate=fee_rate,
        fee_pct=fee_pct,
        cash_available=cash,
    )

    fee = notional * fee_pct / 100.0
    assert qty_with_fee <= qty_no_fee
    assert notional + fee <= cash


def test_risk_and_max_position_caps_still_apply():
    qty, risk_amt, notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=90.0,
        risk_per_trade=0.01,
        maximum_position_pct=0.05,
        minimum_position_size=0.0,
        fee_rate=0.001,
        fee_pct=0.1,
        cash_available=10_000.0,
    )

    assert risk_amt == pytest.approx(100.0)
    assert qty <= 5.0 + 1e-12
    assert notional <= 500.0 + 1e-12


def test_minimum_position_size_checked_after_fee_cap():
    risk_mgr = RiskManager(
        initial_equity=100.0,
        config=RiskConfig(
            risk_per_trade=0.50,
            maximum_position_pct=1.0,
            minimum_position_size=1.0,
            max_concurrent_positions=1,
            daily_loss_limit_pct=0.10,
            max_drawdown_pct=0.20,
        ),
    )

    decision = risk_mgr.evaluate_trade(
        equity=100.0,
        entry_price=100.0,
        stop_price=99.0,
        timestamp=TS,
        fee_rate=0.001,
        fee_pct=0.1,
        cash_available=100.0,
    )

    assert decision.allowed is False
    assert decision.quantity == 0.0
    assert decision.reason == "position size below minimum"


def test_sell_fee_accounting_remains_unchanged():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    risk_mgr = RiskManager(
        initial_equity=10_000.0,
        config=RiskConfig(
            risk_per_trade=0.01,
            maximum_position_pct=0.20,
            minimum_position_size=0.0,
            max_concurrent_positions=1,
            daily_loss_limit_pct=0.10,
            max_drawdown_pct=0.20,
        ),
    )
    engine = ExecutionEngine(
        broker=broker,
        risk_manager=risk_mgr,
        position_manager=PositionManager(),
    )

    opened = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TS,
    )
    assert opened.result.success is True

    cash_before_close = broker.cash
    closed = engine.close_position(
        symbol="BTCUSDT",
        exit_price=110.0,
        timestamp=TS,
    )

    expected_sell_fee = opened.result.quantity * 110.0 * 0.001
    assert closed.result.success is True
    assert closed.result.side == "SELL"
    assert closed.result.fee == pytest.approx(expected_sell_fee)
    assert broker.cash == pytest.approx(
        cash_before_close + opened.result.quantity * 110.0 - expected_sell_fee
    )


def test_tight_cash_fee_and_slippage_executes_end_to_end_without_rejection():
    cash = 1_000.0
    broker = PaperBroker(initial_cash=cash, fee_rate=0.002, slippage_bps=25.0)
    risk_mgr = RiskManager(
        initial_equity=cash,
        config=RiskConfig(
            risk_per_trade=0.50,
            maximum_position_pct=1.0,
            minimum_position_size=0.0,
            max_concurrent_positions=1,
            daily_loss_limit_pct=0.20,
            max_drawdown_pct=0.50,
        ),
    )
    engine = ExecutionEngine(
        broker=broker,
        risk_manager=risk_mgr,
        position_manager=PositionManager(),
    )

    opened = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=33.333333,
        stop_price=32.5,
        timestamp=TS,
        order_id="p3-p1-tight-cash-slip-1",
    )

    assert opened.result.success is True
    assert opened.result.quantity > 0.0
    assert broker.cash >= 0.0


def test_decimal_precision_cash_and_fee_cap_invariant():
    cash = 1_000.0
    entry_price = 33.333333
    stop_price = 32.0
    fee_pct = 0.1
    fee_rate = 0.001
    slippage_bps = 5.0

    qty_no_fee, _, _ = calculate_position_size(
        equity=cash,
        entry_price=entry_price,
        stop_price=stop_price,
        risk_per_trade=0.50,
        maximum_position_pct=1.0,
        minimum_position_size=0.0,
        fee_rate=0.0,
        fee_pct=0.0,
        cash_available=cash,
        slippage_bps=0.0,
    )
    qty_with_fee, _, _ = calculate_position_size(
        equity=cash,
        entry_price=entry_price,
        stop_price=stop_price,
        risk_per_trade=0.50,
        maximum_position_pct=1.0,
        minimum_position_size=0.0,
        fee_rate=fee_rate,
        fee_pct=fee_pct,
        cash_available=cash,
        slippage_bps=slippage_bps,
    )

    eff_buy_price = entry_price * (1.0 + slippage_bps / 10_000.0)
    notional = qty_with_fee * eff_buy_price
    fee = notional * fee_pct / 100.0

    assert qty_with_fee > 0.0
    assert qty_with_fee <= qty_no_fee
    assert notional + fee <= cash



def test_resolve_fee_pct_rejects_bool_values():
    from app.risk.sizing import _resolve_fee_pct

    with pytest.raises(ValueError, match="fee_rate must be finite"):
        _resolve_fee_pct(fee_rate=True, fee_pct=None)
    with pytest.raises(ValueError, match="fee_rate must be finite"):
        _resolve_fee_pct(fee_rate=False, fee_pct=0.1)
    with pytest.raises(ValueError, match="fee_pct must be finite"):
        _resolve_fee_pct(fee_rate=0.0, fee_pct=True)
    with pytest.raises(ValueError, match="fee_pct must be finite"):
        _resolve_fee_pct(fee_rate=0.001, fee_pct=False)


def test_resolve_fee_pct_validates_fee_rate_even_when_fee_pct_provided():
    from app.risk.sizing import _resolve_fee_pct

    with pytest.raises(ValueError, match="fee_rate cannot be negative"):
        _resolve_fee_pct(fee_rate=-0.001, fee_pct=0.1)
    with pytest.raises(ValueError, match="fee_rate must be finite"):
        _resolve_fee_pct(fee_rate=float("nan"), fee_pct=0.1)
    with pytest.raises(ValueError, match="fee_rate must be finite"):
        _resolve_fee_pct(fee_rate=float("inf"), fee_pct=0.1)


def test_resolve_fee_pct_rejects_conflicting_values_and_allows_matching_or_fee_pct_only():
    from app.risk.sizing import _resolve_fee_pct

    assert _resolve_fee_pct(fee_rate=0.0, fee_pct=0.5) == pytest.approx(0.5)
    assert _resolve_fee_pct(fee_rate=0.005, fee_pct=0.5) == pytest.approx(0.5)
    assert _resolve_fee_pct(fee_rate=0.001, fee_pct=None) == pytest.approx(0.1)
    assert _resolve_fee_pct(fee_rate=0.0, fee_pct=None) == 0.0
    assert _resolve_fee_pct(fee_rate=0.0, fee_pct=0.0) == 0.0

    with pytest.raises(ValueError, match="conflict"):
        _resolve_fee_pct(fee_rate=0.001, fee_pct=0.5)
    with pytest.raises(ValueError, match="conflict"):
        _resolve_fee_pct(fee_rate=0.001, fee_pct=0.0)
