from datetime import datetime, timezone, timedelta

import math
import pytest

from app.risk.manager import RiskManager
from app.risk.models import RiskConfig
from app.risk.sizing import calculate_position_size


def test_one_percent_risk_sizing():
    quantity, risk_amount, notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.01,
    )

    assert risk_amount == pytest.approx(100.0)
    assert quantity == pytest.approx(100.0)
    assert notional == pytest.approx(10_000.0)


def test_position_notional_cap_is_enforced():
    quantity, risk_amount, notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.9,
        risk_per_trade=0.01,
        maximum_position_pct=0.5,
    )

    assert risk_amount == pytest.approx(100.0)
    assert notional <= 5_000.0 + 1e-9


def test_invalid_stop_distance_is_rejected():
    with pytest.raises(ValueError, match="stop distance"):
        calculate_position_size(
            equity=10_000.0,
            entry_price=100.0,
            stop_price=100.0,
            risk_per_trade=0.01,
        )


def test_invalid_equity_is_rejected():
    with pytest.raises(ValueError, match="equity"):
        calculate_position_size(
            equity=0.0,
            entry_price=100.0,
            stop_price=99.0,
            risk_per_trade=0.01,
        )


def test_risk_decision_approves_valid_trade():
    manager = RiskManager(initial_equity=10_000.0)

    decision = manager.evaluate_trade(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        timestamp=datetime.now(timezone.utc),
    )

    assert decision.allowed is True
    assert decision.quantity > 0
    assert decision.risk_amount == pytest.approx(100.0)
    assert decision.reason == "approved"


def test_maximum_concurrent_positions_is_enforced():
    manager = RiskManager(
        initial_equity=10_000.0,
        config=RiskConfig(
            max_concurrent_positions=1,
        ),
    )

    assert manager.register_position_open() is True

    decision = manager.evaluate_trade(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        timestamp=datetime.now(timezone.utc),
    )

    assert decision.allowed is False
    assert decision.quantity == 0.0
    assert decision.reason == "maximum concurrent positions reached"


def test_drawdown_circuit_breaker_activates():
    manager = RiskManager(
        initial_equity=10_000.0,
        config=RiskConfig(
            max_drawdown_pct=0.10,
        ),
    )

    timestamp = datetime.now(timezone.utc)

    manager.update_equity(
        equity=9_000.0,
        timestamp=timestamp,
    )

    assert manager.state.halted is True
    assert manager.state.halt_reason == "drawdown limit exceeded"


def test_drawdown_halt_remains_active():
    manager = RiskManager(
        initial_equity=10_000.0,
        config=RiskConfig(
            max_drawdown_pct=0.10,
        ),
    )

    timestamp = datetime.now(timezone.utc)

    manager.update_equity(
        equity=9_000.0,
        timestamp=timestamp,
    )

    manager.update_equity(
        equity=9_500.0,
        timestamp=timestamp,
    )

    assert manager.state.halted is True


def test_daily_loss_limit_activates():
    manager = RiskManager(
        initial_equity=10_000.0,
        config=RiskConfig(
            daily_loss_limit_pct=0.03,
        ),
    )

    timestamp = datetime.now(timezone.utc)

    manager.record_realized_pnl(
        pnl=-300.0,
        timestamp=timestamp,
    )

    assert manager.state.halted is True
    assert manager.state.halt_reason == "daily loss limit exceeded"


def test_new_day_resets_realized_daily_pnl():
    manager = RiskManager(
        initial_equity=10_000.0,
        config=RiskConfig(
            daily_loss_limit_pct=0.03,
        ),
    )

    day_one = datetime(
        2026,
        8,
        25,
        12,
        0,
        tzinfo=timezone.utc,
    )

    day_two = day_one + timedelta(days=1)

    manager.record_realized_pnl(
        pnl=-100.0,
        timestamp=day_one,
    )

    assert manager.state.realized_daily_pnl == pytest.approx(-100.0)

    manager.record_realized_pnl(
        pnl=50.0,
        timestamp=day_two,
    )

    assert manager.state.realized_daily_pnl == pytest.approx(50.0)


def test_halted_trade_returns_zero_quantity():
    manager = RiskManager(
        initial_equity=10_000.0,
        config=RiskConfig(
            max_drawdown_pct=0.10,
        ),
    )

    timestamp = datetime.now(timezone.utc)

    manager.update_equity(
        equity=9_000.0,
        timestamp=timestamp,
    )

    decision = manager.evaluate_trade(
        equity=9_000.0,
        entry_price=100.0,
        stop_price=99.0,
        timestamp=timestamp,
    )

    assert decision.allowed is False
    assert decision.quantity == 0.0


def test_new_day_resets_day_start_equity():
    manager = RiskManager(
        initial_equity=10_000.0,
        config=RiskConfig(
            daily_loss_limit_pct=0.03,
        ),
    )

    day_one = datetime(
        2026,
        8,
        25,
        12,
        0,
        tzinfo=timezone.utc,
    )

    day_two = day_one + timedelta(days=1)

    manager.update_equity(
        equity=9_500.0,
        timestamp=day_one,
    )

    manager.update_equity(
        equity=9_400.0,
        timestamp=day_two,
    )

    assert manager.state.day_start_equity == pytest.approx(9_400.0)
    assert manager.state.realized_daily_pnl == pytest.approx(0.0)


def test_invalid_maximum_position_pct_is_rejected():
    # P5: invalid configs fail fast at construction time.
    with pytest.raises(
        ValueError,
        match="maximum_position_pct",
    ):
        RiskManager(
            initial_equity=10_000.0,
            config=RiskConfig(
                maximum_position_pct=0.0,
            ),
        )

def test_restore_open_positions_updates_concurrent_position_count():
    manager = RiskManager(
        initial_equity=10_000.0,
        config=RiskConfig(
            max_concurrent_positions=3,
        ),
    )

    manager.restore_open_positions(2)

    assert manager.state.concurrent_positions == 2

def test_restore_open_positions_rejects_negative_count():
    manager = RiskManager(
        initial_equity=10_000.0,
        config=RiskConfig(
            max_concurrent_positions=3,
        ),
    )

    with pytest.raises(
        ValueError,
        match="count must be greater than or equal to zero",
    ):
        manager.restore_open_positions(-1)


def test_restore_open_positions_rejects_count_above_maximum():
    manager = RiskManager(
        initial_equity=10_000.0,
        config=RiskConfig(
            max_concurrent_positions=3,
        ),
    )

    with pytest.raises(
        ValueError,
        match="restored open positions exceed",
    ):
        manager.restore_open_positions(4)

# ---------------------------------------------------------------------------
# Phase 3 P1: fee-aware BUY sizing
# ---------------------------------------------------------------------------


def test_zero_fee_preserves_legacy_sizing():
    quantity, risk_amount, notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.01,
        fee_rate=0.0,
    )

    assert risk_amount == pytest.approx(100.0)
    assert quantity == pytest.approx(100.0)
    assert notional == pytest.approx(10_000.0)


def test_fee_aware_quantity_fills_exactly_at_cash_boundary():
    # 0.1% fee: cash_quantity = 10_000 / (100 * 1.001) ~= 99.9001
    quantity, risk_amount, notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.01,
        fee_rate=0.001,
        cash_available=10_000.0,
    )

    assert 0.0 < quantity <= 100.0
    assert quantity * 100.0 * 1.001 <= 10_000.0 + 1e-6
    # risk invariant: quantity * stop_distance <= equity * risk_per_trade
    assert quantity * 1.0 <= 100.0 + 1e-6
    # cap invariant: quantity * entry_price <= equity * maximum_position_pct
    assert notional <= 10_000.0 + 1e-6


def test_cash_constraint_reduces_quantity_below_risk_limited_quantity():
    # Cash-bound case: risk would allow 100 units but cash can only pay for ~50.
    quantity, risk_amount, notional = calculate_position_size(
        equity=1_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.10,  # risk-limited quantity = 1_000 * 0.10 / 1.0 = 100
        maximum_position_pct=10.0,  # cap must not bind; only cash does
        fee_rate=0.001,
        cash_available=5_000.0,
    )

    # cash allows only ~49.75 units; risk (100) and cap (100) are non-binding
    assert quantity == pytest.approx(5_000.0 / (100.0 * 1.001))
    assert quantity < 100.0
    assert quantity * 100.0 * 1.001 <= 5_000.0 + 1e-6


def test_fee_aware_quantity_never_exceeds_zero_fee_quantity():
    zero_fee_quantity, _, _ = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.01,
        fee_rate=0.0,
    )
    for fee_rate in (0.0001, 0.001, 0.005, 0.01):
        fee_quantity, _, _ = calculate_position_size(
            equity=10_000.0,
            entry_price=100.0,
            stop_price=99.0,
            risk_per_trade=0.01,
            fee_rate=fee_rate,
            cash_available=10_000.0,
        )
        assert fee_quantity <= zero_fee_quantity + 1e-12


def test_fee_rate_negative_is_rejected():
    with pytest.raises(ValueError, match="fee_rate"):
        calculate_position_size(
            equity=10_000.0,
            entry_price=100.0,
            stop_price=99.0,
            risk_per_trade=0.01,
            fee_rate=-0.001,
            cash_available=10_000.0,
        )


def test_fee_rate_non_finite_is_rejected():
    with pytest.raises(ValueError, match="finite"):
        calculate_position_size(
            equity=10_000.0,
            entry_price=100.0,
            stop_price=99.0,
            risk_per_trade=0.01,
            fee_rate=float("nan"),
            cash_available=10_000.0,
        )


def test_fee_rate_requires_cash_available():
    with pytest.raises(ValueError, match="cash_available"):
        calculate_position_size(
            equity=10_000.0,
            entry_price=100.0,
            stop_price=99.0,
            risk_per_trade=0.01,
            fee_rate=0.001,
        )


def test_cash_available_zero_returns_zero_negative_raises():
    # 0.0 is now allowed and returns zero quantity
    quantity, risk_amount, notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.01,
        fee_rate=0.001,
        cash_available=0.0,
    )
    assert quantity == 0.0
    assert risk_amount == pytest.approx(100.0)
    assert notional == 0.0

    # Negative cash still raises
    with pytest.raises(ValueError, match="cash_available cannot be negative"):
        calculate_position_size(
            equity=10_000.0,
            entry_price=100.0,
            stop_price=99.0,
            risk_per_trade=0.01,
            fee_rate=0.001,
            cash_available=-1.0,
        )


def test_minimum_position_size_validation_occurs_after_fee_adjustment():
    # Phase 3 P2: with a (deliberately extreme) 50% fee, the
    # friction-adjusted stop quantity is the binding cap:
    # unit loss = 100*1.5 - 99*0.5 = 100.5, risk budget 50 ->
    # quantity ~= 0.498. That is below minimum_position_size=10.0, so
    # the post-cap minimum check rejects even though the cash cap
    # alone would have allowed 4500 / (100*1.5) = 30.0 units.
    quantity, risk_amount, notional = calculate_position_size(
        equity=1_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.05,  # risk budget = 50.0
        maximum_position_pct=10.0,
        minimum_position_size=10.0,
        fee_rate=0.5,
        cash_available=4_500.0,
    )

    assert quantity == 0.0
    assert notional == 0.0
    assert risk_amount == pytest.approx(50.0)

    quantity, risk_amount, notional = calculate_position_size(
        equity=1_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.05,
        maximum_position_pct=10.0,
        minimum_position_size=35.0,
        fee_rate=0.5,
        cash_available=4_500.0,
    )

    # Friction-adjusted quantity (~0.498) < minimum_position_size=35.0 -> reject
    assert quantity == 0.0
    assert notional == 0.0


def test_manager_forwards_fee_rate_and_cash_to_sizing():
    manager = RiskManager(
        initial_equity=10_000.0,
        config=RiskConfig(
            risk_per_trade=0.01,
            maximum_position_pct=1.0,
            minimum_position_size=0.0,
        ),
    )

    decision = manager.evaluate_trade(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        timestamp=datetime.now(timezone.utc),
        fee_rate=0.001,
        cash_available=10_000.0,
    )

    assert decision.allowed is True
    assert decision.quantity * 100.0 * 1.001 <= 10_000.0 + 1e-6
    assert decision.quantity <= 100.0


def test_manager_zero_fee_and_no_cash_preserves_legacy_decision():
    manager = RiskManager(
        initial_equity=10_000.0,
        config=RiskConfig(
            risk_per_trade=0.01,
            maximum_position_pct=1.0,
            minimum_position_size=0.0,
        ),
    )

    decision = manager.evaluate_trade(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        timestamp=datetime.now(timezone.utc),
    )

    assert decision.allowed is True
    assert decision.quantity == pytest.approx(100.0)
    assert decision.risk_amount == pytest.approx(100.0)
    assert decision.position_notional == pytest.approx(10_000.0)


# ---------------------------------------------------------------------------
# Zero-cash regression tests
# ---------------------------------------------------------------------------


def test_zero_cash_returns_zero_quantity_without_raising():
    # cash_available == 0.0 should return zero quantity, not raise
    quantity, risk_amount, notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.01,
        fee_rate=0.001,
        fee_pct=0.10,
        cash_available=0.0,
    )

    assert quantity == 0.0
    assert risk_amount == pytest.approx(100.0)
    assert notional == 0.0


def test_negative_cash_raises():
    with pytest.raises(ValueError, match="cash_available cannot be negative"):
        calculate_position_size(
            equity=10_000.0,
            entry_price=100.0,
            stop_price=99.0,
            risk_per_trade=0.01,
            fee_rate=0.001,
            fee_pct=0.10,
            cash_available=-1.0,
        )


def test_non_finite_cash_raises():
    with pytest.raises(ValueError, match="cash_available must be finite"):
        calculate_position_size(
            equity=10_000.0,
            entry_price=100.0,
            stop_price=99.0,
            risk_per_trade=0.01,
            fee_rate=0.001,
            fee_pct=0.10,
            cash_available=float("nan"),
        )


def test_manager_denies_zero_cash_trade():
    manager = RiskManager(
        initial_equity=10_000.0,
        config=RiskConfig(
            risk_per_trade=0.01,
            maximum_position_pct=1.0,
            minimum_position_size=0.0,
        ),
    )

    decision = manager.evaluate_trade(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        timestamp=datetime.now(timezone.utc),
        fee_rate=0.001,
        fee_pct=0.10,
        cash_available=0.0,
    )

    assert decision.allowed is False
    assert decision.quantity == 0.0
    assert decision.reason == "position size below minimum"


# ---------------------------------------------------------------------------
# Fee affordability verification tests (Finding 1)
# ---------------------------------------------------------------------------


def test_fee_affordability_checked_with_fee_rate_only_no_fee_pct():
    """
    When fee_pct is None but fee_rate is provided, affordability should still
    be verified using the fee_rate-derived percentage.
    """
    # fee_rate=0.001 (0.1%), fee_pct=None
    # cash=100, entry=100 -> cash cap gives ~0.999 units
    # risk allows 100 units, but cash cap + minimum=1.0 should reject
    quantity, risk_amount, notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.01,
        fee_rate=0.001,
        fee_pct=None,
        cash_available=100.0,
        minimum_position_size=1.0,
    )
    # Cash-limited qty ≈ 100 / 100.1 ≈ 0.999 < minimum_position_size=1.0 -> rejected
    assert quantity == 0.0
    assert notional == 0.0


def test_fee_affordability_checked_with_fee_pct_zero():
    """
    When fee_pct=0.0, affordability is verified with zero fee (notional <= cash).
    """
    quantity, risk_amount, notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.01,
        fee_rate=0.0,
        fee_pct=0.0,
        cash_available=50.0,
    )
    # Zero fee: cash_quantity = 50 / 100 = 0.5
    # risk allows 100, max_notional allows 100, cash allows 0.5
    # quantity = 0.5, notional = 50 <= cash_available=50
    assert quantity == pytest.approx(0.5)
    assert notional == pytest.approx(50.0)
    # Verify affordability: notional <= cash (zero fee case)
    assert notional <= 50.0


def test_fee_affordability_floating_point_boundary():
    """
    Floating-point boundary: cash=100.10, entry=100, fee_pct=0.10
    Exactly 1 unit should be affordable: notional=100, fee=0.10, total=100.10
    """
    quantity, risk_amount, notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.01,
        fee_rate=0.001,
        fee_pct=0.10,
        cash_available=100.10,
    )
    assert quantity == pytest.approx(1.0)
    # Exact broker verification: total_cost = 100 + 0.10 = 100.10 <= 100.10
    notional = quantity * 100.0
    fee = notional * 0.10 / 100.0
    total_cost = notional + fee
    assert total_cost <= 100.10


def test_fee_rate_times_100_not_equal_fee_pct():
    """
    fee_rate * 100 does not exactly reproduce fee_pct.
    Example: fee_pct=0.133333... (1/7.5), fee_rate=0.001333...
    The implementation should use fee_pct for verification, not fee_rate*100.
    """
    # fee_pct=1/7.5 ≈ 0.133333..., fee_rate=0.001333...
    # If we used fee_rate*100 = 0.1333... for verification, it might differ
    # The implementation should use the provided fee_pct directly.
    fee_pct = 1.0 / 7.5  # 0.133333...
    fee_rate = fee_pct / 100.0
    # These are exactly equal in Python float, so let's use a case where they differ
    # Actually, fee_rate is always fee_pct/100 in our implementation.
    # The point is: if someone passes contradictory values, fee_pct wins.
    # Let's test that fee_pct is used for verification, not fee_rate*100.
    quantity, risk_amount, notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.01,
        fee_rate=0.001,  # implies 0.10%
        fee_pct=0.15,    # but actual fee is 0.15% - contradictory!
        cash_available=100.15,
    )
    # Should use fee_pct=0.15 for verification
    # 1 unit: notional=100, fee=0.15, total=100.15 <= 100.15 -> allowed
    assert quantity == pytest.approx(1.0)
    notional = quantity * 100.0
    fee = notional * 0.15 / 100.0
    total_cost = notional + fee
    assert total_cost <= 100.15


def test_contradictory_fee_inputs_uses_fee_pct():
    """
    When fee_rate and fee_pct are both provided but inconsistent,
    fee_pct is the authoritative source (matches broker's stored value).
    The function should recompute fee_rate from fee_pct for consistency.
    """
    # fee_rate=0.001 (0.1%), fee_pct=0.20 (0.2%) - contradictory
    # Implementation should use fee_pct for both estimation and verification
    quantity, risk_amount, notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.01,
        fee_rate=0.001,
        fee_pct=0.20,
        cash_available=100.20,
    )
    # Should use fee_pct=0.20 for cash cap estimation: 100.20 / (100 * 1.002) ≈ 1.0
    assert quantity == pytest.approx(1.0)
    # Verification uses fee_pct=0.20: notional=100, fee=0.20, total=100.20 <= 100.20
    notional = quantity * 100.0
    fee = notional * 0.20 / 100.0
    total_cost = notional + fee
    assert total_cost <= 100.20


def test_fee_affordability_zero_fee_pct_positive_fee_rate():
    """
    fee_pct=0.0 but fee_rate>0 (legacy caller confusion).
    Should use fee_pct=0.0 for verification.
    """
    quantity, risk_amount, notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.01,
        fee_rate=0.001,
        fee_pct=0.0,
        cash_available=50.0,
    )
    # fee_pct=0.0 is authoritative: zero fee
    # cash_quantity = 50 / 100 = 0.5
    assert quantity == pytest.approx(0.5)
    assert notional == pytest.approx(50.0)
    # Zero fee verification: notional <= cash
    assert notional <= 50.0


def test_fee_affordability_none_fee_pct_zero_fee_rate():
    """
    fee_pct=None, fee_rate=0.0 (legacy caller).
    Should assume zero fee and verify notional <= cash.
    """
    quantity, risk_amount, notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.01,
        fee_rate=0.0,
        fee_pct=None,
        cash_available=50.0,
    )
    # No fee: cash_quantity = 50 / 100 = 0.5
    assert quantity == pytest.approx(0.5)
    assert notional == pytest.approx(50.0)
    # Zero fee verification: notional <= cash
    assert notional <= 50.0


def test_floating_point_boundary_cash_adjustment_exercises_nextafter():
    """
    Regression test: floating-point rounding makes the unadjusted candidate
    exceed available cash, forcing the math.nextafter() step-down loop.

    entry_price=100.0, fee_rate=0.005, fee_pct=0.5, cash_available=1000.0
    Unadjusted cash_quantity = 1000 / (100 * 1.005) = 9.950248756...
    Candidate qty = 9.950248756...
    notional = 9.950248756... * 100 = 995.024875...
    fee = notional * 0.5 / 100 = 4.975124...
    total_cost = 1000.0 (exactly at boundary in exact math)
    But due to FP rounding, total_cost may slightly exceed 1000.0.
    The verification loop should step down with math.nextafter until affordable.
    """
    quantity, risk_amount, notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.01,
        fee_rate=0.005,
        fee_pct=0.5,
        cash_available=1000.0,
        minimum_position_size=0.0,
    )

    # Verify the result satisfies exact broker arithmetic
    assert quantity > 0
    actual_notional = quantity * 100.0
    actual_fee = actual_notional * 0.5 / 100.0
    actual_total = actual_notional + actual_fee
    assert actual_total <= 1000.0, f"total_cost {actual_total} exceeds cash 1000.0"

    # The unadjusted candidate would be:
    unadjusted_qty = 1000.0 / (100.0 * 1.005)
    unadjusted_notional = unadjusted_qty * 100.0
    unadjusted_fee = unadjusted_notional * 0.5 / 100.0
    unadjusted_total = unadjusted_notional + unadjusted_fee
    # If unadjusted_total > 1000.0 due to FP, the loop must have run
    # Verify our returned quantity is <= unadjusted (stepped down or equal)
    assert quantity <= unadjusted_qty + 1e-15


def test_floating_point_step_down_exercises_nextafter_loop():
    """
    Deterministic case proving the math.nextafter() step-down loop runs.

    With cash=999.99, entry=100.0, fee_rate=0.005, fee_pct=0.5:
      unadjusted_qty = 999.99 / (100 * 1.005) = 9.950149253731345
      unadjusted_total = 999.9900000000001 > 999.99  (FP rounding)
    so the first candidate is unaffordable and the loop must step down
    exactly once: returned == math.nextafter(unadjusted_qty, 0.0).
    (With cash=1000.0 the unadjusted total is exactly 1000.0 and no
    step-down occurs, hence this separate fixture.)
    """
    cash = 999.99
    unadjusted_qty = cash / (100.0 * 1.005)
    unadjusted_notional = unadjusted_qty * 100.0
    unadjusted_total = unadjusted_notional + unadjusted_notional * 0.5 / 100.0
    # Precondition: FP rounding makes the unadjusted candidate unaffordable
    assert unadjusted_total > cash

    quantity, risk_amount, notional = calculate_position_size(
        equity=100_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.01,
        maximum_position_pct=10.0,
        fee_rate=0.005,
        fee_pct=0.5,
        cash_available=cash,
        minimum_position_size=0.0,
    )

    # Exactly one nextafter step-down proves the loop body executed
    assert quantity == math.nextafter(unadjusted_qty, 0.0)
    assert quantity < unadjusted_qty
    # Final quantity satisfies exact broker arithmetic
    actual_notional = quantity * 100.0
    actual_total = actual_notional + actual_notional * 0.5 / 100.0
    assert actual_total <= cash


# ---------------------------------------------------------------------------
# Fee validation tests (polish)
# ---------------------------------------------------------------------------


def test_fee_pct_non_finite_raises():
    with pytest.raises(ValueError, match="fee_pct must be finite"):
        calculate_position_size(
            equity=10_000.0,
            entry_price=100.0,
            stop_price=99.0,
            risk_per_trade=0.01,
            fee_rate=0.001,
            fee_pct=float("nan"),
            cash_available=10_000.0,
        )


def test_fee_pct_negative_raises():
    with pytest.raises(ValueError, match="fee_pct cannot be negative"):
        calculate_position_size(
            equity=10_000.0,
            entry_price=100.0,
            stop_price=99.0,
            risk_per_trade=0.01,
            fee_rate=0.001,
            fee_pct=-0.1,
            cash_available=10_000.0,
        )


def test_fee_pct_positive_infinity_raises():
    with pytest.raises(ValueError, match="fee_pct must be finite"):
        calculate_position_size(
            equity=10_000.0,
            entry_price=100.0,
            stop_price=99.0,
            risk_per_trade=0.01,
            fee_rate=0.001,
            fee_pct=float("inf"),
            cash_available=10_000.0,
        )


def test_fee_pct_negative_infinity_raises():
    with pytest.raises(ValueError, match="fee_pct must be finite"):
        calculate_position_size(
            equity=10_000.0,
            entry_price=100.0,
            stop_price=99.0,
            risk_per_trade=0.01,
            fee_rate=0.001,
            fee_pct=float("-inf"),
            cash_available=10_000.0,
        )


# ---------------------------------------------------------------------------
# Cash validation: non-finite coverage (polish)
# ---------------------------------------------------------------------------


def test_cash_available_positive_infinity_raises():
    with pytest.raises(ValueError, match="cash_available must be finite"):
        calculate_position_size(
            equity=10_000.0,
            entry_price=100.0,
            stop_price=99.0,
            risk_per_trade=0.01,
            fee_rate=0.001,
            fee_pct=0.10,
            cash_available=float("inf"),
        )


def test_cash_available_negative_infinity_raises():
    with pytest.raises(ValueError, match="cash_available must be finite"):
        calculate_position_size(
            equity=10_000.0,
            entry_price=100.0,
            stop_price=99.0,
            risk_per_trade=0.01,
            fee_rate=0.001,
            fee_pct=0.10,
            cash_available=float("-inf"),
        )


# ---------------------------------------------------------------------------
# Non-finite intermediate values tests (Finding 5)
# ---------------------------------------------------------------------------


def test_non_finite_quantity_returns_zero():
    """
    If quantity calculation produces non-finite value, return zero.
    This is triggered by overflow in risk_amount / stop_distance.
    """
    quantity, risk_amount, notional = calculate_position_size(
        equity=1e300,
        entry_price=1e-100,
        stop_price=2e-100,
        risk_per_trade=1.0,
        fee_rate=0.0,
        fee_pct=0.0,
        cash_available=1e300,
    )
    # The verification loop catches non-finite notional and returns zero
    assert quantity == 0.0
    assert risk_amount == pytest.approx(1e300)
    assert notional == 0.0


def test_non_finite_notional_returns_zero():
    """
    If the final position_notional overflows to infinity, fail closed.

    A huge maximum_position_pct makes max_notional/max_quantity infinite,
    so the (finite) risk-limited quantity survives the min() cap check.
    quantity * entry_price then overflows, exercising the final
    non-finite check in calculate_position_size(). Note 1e308 - 1.0 == 1e308
    in binary floating point, so the stop must differ by a representable
    amount at this scale (entry_price=1e10, stop=1e10-1 is exact).
    """
    quantity, risk_amount, notional = calculate_position_size(
        equity=1e308,
        entry_price=1e10,
        stop_price=1e10 - 1.0,
        risk_per_trade=1.0,
        maximum_position_pct=1e10,
        fee_rate=0.0,
        fee_pct=0.0,
        cash_available=None,
    )
    # quantity * entry_price overflows to inf -> fail closed to zero
    assert quantity == 0.0
    assert risk_amount == pytest.approx(1e308)
    assert notional == 0.0
    assert math.isfinite(risk_amount)


def test_overflow_in_intermediate_arithmetic():
    """
    Large values that could overflow intermediate calculations should fail closed.
    """
    # Use very large equity and tiny stop_distance to create huge raw_quantity
    quantity, risk_amount, notional = calculate_position_size(
        equity=1e300,
        entry_price=1e-100,
        stop_price=2e-100,
        risk_per_trade=1.0,
        fee_rate=0.0,
        fee_pct=0.0,
        cash_available=1e300,
    )
    # The verification loop should catch non-finite notional and return zero
    assert math.isfinite(quantity)
    assert math.isfinite(notional)


def test_p1_zero_fee_parity_and_no_increase_over_zero_fee():
    base_qty, base_risk, base_notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.01,
        maximum_position_pct=1.0,
        minimum_position_size=0.0,
        fee_rate=0.0,
        fee_pct=0.0,
        cash_available=10_000.0,
    )
    assert base_qty == pytest.approx(100.0)
    assert base_risk == pytest.approx(100.0)
    assert base_notional == pytest.approx(10_000.0)

    for fee_rate in (0.0005, 0.001, 0.005):
        fee_qty, fee_risk, fee_notional = calculate_position_size(
            equity=10_000.0,
            entry_price=100.0,
            stop_price=99.0,
            risk_per_trade=0.01,
            maximum_position_pct=1.0,
            minimum_position_size=0.0,
            fee_rate=fee_rate,
            cash_available=10_000.0,
        )
        assert fee_qty <= base_qty
        assert fee_notional <= base_notional
        assert fee_risk == pytest.approx(100.0)
        total_cost = fee_notional + (fee_notional * fee_rate)
        assert total_cost <= 10_000.0


def test_p1_max_position_pct_and_min_size_post_check():
    qty, _, notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.05,
        maximum_position_pct=0.20,
        minimum_position_size=0.0,
        fee_rate=0.001,
        cash_available=10_000.0,
    )
    assert notional <= 2_000.0 + 1e-9
    assert qty > 0.0

    rejected_qty, _, rejected_notional = calculate_position_size(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=99.0,
        risk_per_trade=0.05,
        maximum_position_pct=0.20,
        minimum_position_size=25.0,
        fee_rate=0.001,
        cash_available=10_000.0,
    )
    assert rejected_qty == 0.0
    assert rejected_notional == 0.0
