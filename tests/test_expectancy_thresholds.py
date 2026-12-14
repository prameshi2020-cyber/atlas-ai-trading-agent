import pytest

from app.analysis.expectancy_thresholds import (
    build_ratio_scenarios,
    min_win_rate_for_breakeven,
    required_avg_win_for_win_rate,
)


def test_min_win_rate_one_to_one():
    assert min_win_rate_for_breakeven(40.85, 40.85) == pytest.approx(0.5)


def test_required_avg_win_at_40_pct():
    assert required_avg_win_for_win_rate(0.4, 40.85) == pytest.approx(40.85 * 1.5)


def test_build_ratio_scenarios_count():
    rows = build_ratio_scenarios(40.85)
    assert len(rows) == 6
    assert rows[3].payoff_ratio == 2.0
    assert rows[3].min_win_rate == pytest.approx(1.0 / 3.0)


def test_invalid_inputs_raise():
    with pytest.raises(ValueError):
        min_win_rate_for_breakeven(0.0, 40.85)
    with pytest.raises(ValueError):
        required_avg_win_for_win_rate(1.0, 40.85)
