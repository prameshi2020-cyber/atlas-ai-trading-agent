import pytest

from app.analysis.trade_quality_metrics import (
    compute_friction_breakeven,
    compute_max_drawdown,
    compute_payoff_ratio,
    compute_profit_factor,
)


def test_profit_factor_and_payoff_ratio():
    pnls = [100.0, -50.0, 50.0, -25.0]
    assert compute_profit_factor(pnls) == pytest.approx(150.0 / 75.0)
    assert compute_payoff_ratio(pnls) == pytest.approx(75.0 / 37.5)


def test_profit_factor_no_losses_returns_none():
    assert compute_profit_factor([20.0, 30.0]) is None


def test_friction_breakeven():
    res = compute_friction_breakeven([10.0, 12.0], [5.0, 3.0])
    assert res["total_friction"] == pytest.approx(30.0)
    assert res["avg_friction_per_trade"] == pytest.approx(15.0)


def test_max_drawdown():
    dd = compute_max_drawdown([-40.0, -60.0, 20.0, -30.0], initial_equity=1000.0)
    assert dd.max_drawdown == pytest.approx(110.0)
    assert dd.peak_equity == pytest.approx(1000.0)
    assert dd.trough_equity == pytest.approx(890.0)
