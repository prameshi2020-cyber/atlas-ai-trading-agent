"""
Regression tests for friction-adjusted stop sizing, trade expectancy, and friction ratio.
"""

import pytest

from app.analysis.journal_analytics import compute_friction_ratio, compute_trade_expectancy
from app.risk.sizing import calculate_friction_adjusted_stop_quantity


def test_friction_adjusted_stop_sizing_zero_friction_matches_raw_stop():
    qty, risk_amt, unit_loss = calculate_friction_adjusted_stop_quantity(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=95.0,
        risk_per_trade=0.01,
        side="LONG",
        fee_rate=0.0,
        slippage_bps=0.0,
    )
    assert risk_amt == pytest.approx(100.0)
    assert unit_loss == pytest.approx(5.0)
    assert qty == pytest.approx(20.0)


def test_friction_adjusted_stop_sizing_reduces_qty_for_long_and_short():
    qty_long_raw, _, _ = calculate_friction_adjusted_stop_quantity(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=95.0,
        risk_per_trade=0.01,
        side="LONG",
        fee_rate=0.0,
        slippage_bps=0.0,
    )
    qty_long_fric, _, loss_long = calculate_friction_adjusted_stop_quantity(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=95.0,
        risk_per_trade=0.01,
        side="LONG",
        fee_rate=0.001,
        slippage_bps=5.0,
    )
    assert loss_long > 5.0
    assert qty_long_fric < qty_long_raw

    qty_short_raw, _, _ = calculate_friction_adjusted_stop_quantity(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=105.0,
        risk_per_trade=0.01,
        side="SHORT",
        fee_rate=0.0,
        slippage_bps=0.0,
    )
    qty_short_fric, _, loss_short = calculate_friction_adjusted_stop_quantity(
        equity=10_000.0,
        entry_price=100.0,
        stop_price=105.0,
        risk_per_trade=0.01,
        side="SHORT",
        fee_rate=0.001,
        slippage_bps=5.0,
    )
    assert loss_short > 5.0
    assert qty_short_fric < qty_short_raw


def test_expectancy_and_friction_ratio_calculations():
    stats = compute_trade_expectancy([50.0, -20.0, -30.0, 40.0])
    assert stats["trades"] == 4
    assert stats["wins"] == 2
    assert stats["losses"] == 2
    assert stats["win_rate"] == pytest.approx(0.5)
    assert stats["avg_win"] == pytest.approx(45.0)
    assert stats["avg_loss"] == pytest.approx(25.0)
    assert stats["expectancy"] == pytest.approx(10.0)

    ratio = compute_friction_ratio(
        fees=[10.0, 10.0],
        slippage_costs=[5.0, 5.0],
        gross_pnls=[-20.0, 40.0],
    )
    assert ratio == pytest.approx(30.0 / 60.0)

    assert compute_friction_ratio(fees=[5.0], slippage_costs=[2.0], gross_pnls=[]) == 0.0
    assert compute_trade_expectancy([])["expectancy"] == 0.0
