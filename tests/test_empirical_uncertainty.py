from __future__ import annotations

import ast
import json
from pathlib import Path

import numpy as np
import pytest

from app.analysis.empirical_uncertainty import (
    adjust_p_values,
    bootstrap_confidence_interval,
    deflated_sharpe_ratio,
    estimate_effective_sample_size,
    probability_of_backtest_overfitting,
)


def sample_returns(n=160):
    rng = np.random.default_rng(42)
    return rng.normal(0.001, 0.02, n)


def test_bootstrap_is_reproducible_and_reports_percentile_interval():
    x = sample_returns()
    a = bootstrap_confidence_interval(x, n_resamples=500, seed=7)
    b = bootstrap_confidence_interval(x, n_resamples=500, seed=7)
    assert a == b
    assert a.lower <= a.estimate <= a.upper
    assert a.to_dict()["advisory_only"] is True
    json.dumps(a.to_dict(), allow_nan=False)


def test_moving_block_bootstrap_requires_explicit_valid_block_length():
    x = sample_returns()
    with pytest.raises(ValueError, match="block_length"):
        bootstrap_confidence_interval(x, method="moving_block")
    result = bootstrap_confidence_interval(x, method="moving_block", block_length=8, n_resamples=300)
    assert result.method == "moving_block"
    assert result.block_length == 8


@pytest.mark.parametrize("kwargs", [
    {"metric": "median"}, {"confidence_level": 1.0}, {"n_resamples": 20},
    {"method": "stationary"}, {"method": "iid", "block_length": 4},
])
def test_bootstrap_rejects_unsupported_configuration(kwargs):
    with pytest.raises(ValueError):
        bootstrap_confidence_interval(sample_returns(), **kwargs)


def test_sharpe_bootstrap_and_constant_returns_fail_closed():
    result = bootstrap_confidence_interval(sample_returns(), metric="sharpe", n_resamples=250)
    assert result.metric == "sharpe"
    with pytest.raises(ValueError, match="zero-variance"):
        bootstrap_confidence_interval([0.1] * 30, metric="sharpe", n_resamples=250)


def test_multiple_testing_adjustments_preserve_original_order():
    p = [0.01, 0.04, 0.03]
    assert adjust_p_values(p, method="bonferroni") == pytest.approx((0.03, 0.12, 0.09))
    assert adjust_p_values(p, method="holm") == pytest.approx((0.03, 0.06, 0.06))
    assert adjust_p_values(p, method="bh_fdr") == pytest.approx((0.03, 0.04, 0.04))


@pytest.mark.parametrize("p", [[], [float("nan")], [-0.1], [1.1], [[0.1, 0.2]]])
def test_multiple_testing_rejects_invalid_p_values(p):
    with pytest.raises(ValueError):
        adjust_p_values(p)


def test_deflated_sharpe_accounts_for_trial_count_and_reports_assumptions():
    x = sample_returns()
    one = deflated_sharpe_ratio(x, trials=1)
    many = deflated_sharpe_ratio(x, trials=100)
    assert many.expected_max_sharpe > one.expected_max_sharpe
    assert many.probability_sharpe_is_greater < one.probability_sharpe_is_greater
    assert len(many.assumptions) >= 3
    json.dumps(many.to_dict(), allow_nan=False)


@pytest.mark.parametrize("kwargs", [{"trials": 0}, {"trials": True}, {"trials": 2.5}, {"trials": 2, "benchmark_sharpe": float("nan")}])
def test_deflated_sharpe_rejects_invalid_configuration(kwargs):
    with pytest.raises(ValueError):
        deflated_sharpe_ratio(sample_returns(), **kwargs)


def test_deflated_sharpe_requires_non_degenerate_sample():
    with pytest.raises(ValueError, match="zero-variance"):
        deflated_sharpe_ratio([1.0] * 10, trials=2)


def test_pbo_cscv_reports_all_combinations_and_bounded_probability():
    rng = np.random.default_rng(123)
    matrix = rng.normal(0.0, 0.02, size=(40, 5))
    result = probability_of_backtest_overfitting(matrix)
    assert result.splits_evaluated > 0
    assert result.probability_backtest_overfitting in (0.0, 1.0) or 0 < result.probability_backtest_overfitting < 1
    assert result.candidate_count == 5
    json.dumps(result.to_dict(), allow_nan=False)


@pytest.mark.parametrize("matrix", [
    [[0.1]], [[0.1, 0.2]] * 7, [[0.1, float("nan")]] * 8,
])
def test_pbo_rejects_too_small_or_non_finite_matrix(matrix):
    with pytest.raises(ValueError):
        probability_of_backtest_overfitting(matrix)


def test_pbo_enforces_split_limit():
    with pytest.raises(ValueError, match="max_splits"):
        probability_of_backtest_overfitting(np.ones((20, 3)), max_splits=2)


def test_effective_sample_size_discloses_autocorrelation_discount():
    rng = np.random.default_rng(11)
    noise = rng.normal(0, 1, 400)
    x = np.empty(400)
    x[0] = noise[0]
    for i in range(1, len(x)):
        x[i] = 0.75 * x[i - 1] + noise[i]
    report = estimate_effective_sample_size(x, sample_unit="observations", max_lag=20)
    assert 1 <= report.effective_observations < report.raw_observations
    assert report.ratio < 1
    assert report.max_lag_used > 0


def test_effective_sample_size_validates_unit_lags_and_constant_series():
    with pytest.raises(ValueError, match="sample_unit"):
        estimate_effective_sample_size(sample_returns(), sample_unit="bars")
    with pytest.raises(ValueError, match="max_lag"):
        estimate_effective_sample_size(sample_returns(), sample_unit="trades", max_lag=10000)
    with pytest.raises(ValueError, match="constant"):
        estimate_effective_sample_size([1.0] * 30, sample_unit="trades")


def test_module_has_no_network_or_execution_imports():
    path = Path(__file__).resolve().parents[1] / "app" / "analysis" / "empirical_uncertainty.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    forbidden = ("app.trading", "app.risk", "app.strategy", "requests", "httpx",
                 "aiohttp", "ccxt", "socket", "urllib.request")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported = [node.module]
        else:
            continue
        assert not any(name == prefix or name.startswith(prefix + ".")
                       for name in imported for prefix in forbidden)
