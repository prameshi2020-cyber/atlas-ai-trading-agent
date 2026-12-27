from __future__ import annotations

from dataclasses import asdict, dataclass
from itertools import combinations
import math
from statistics import NormalDist
from typing import Iterable

import numpy as np


@dataclass(frozen=True, slots=True)
class BootstrapInterval:
    metric: str
    estimate: float
    lower: float
    upper: float
    confidence_level: float
    resamples: int
    method: str
    block_length: int | None
    seed: int

    def to_dict(self) -> dict:
        return {**asdict(self), "advisory_only": True, "execution_authority": "none"}


@dataclass(frozen=True, slots=True)
class DeflatedSharpeReport:
    observed_sharpe: float
    benchmark_sharpe: float
    expected_max_sharpe: float
    probability_sharpe_is_greater: float
    observations: int
    trials: int
    skewness: float
    excess_kurtosis: float
    assumptions: tuple[str, ...]

    def to_dict(self) -> dict:
        return {**asdict(self), "assumptions": list(self.assumptions),
                "advisory_only": True, "execution_authority": "none"}


@dataclass(frozen=True, slots=True)
class PBOReport:
    probability_backtest_overfitting: float
    splits_evaluated: int
    candidate_count: int
    period_count: int
    median_oos_rank_percentile: float
    assumptions: tuple[str, ...]

    def to_dict(self) -> dict:
        return {**asdict(self), "assumptions": list(self.assumptions),
                "advisory_only": True, "execution_authority": "none"}


@dataclass(frozen=True, slots=True)
class EffectiveSampleReport:
    raw_observations: int
    effective_observations: float
    ratio: float
    max_lag_used: int
    sample_unit: str
    assumptions: tuple[str, ...]

    def to_dict(self) -> dict:
        return {**asdict(self), "assumptions": list(self.assumptions),
                "advisory_only": True, "execution_authority": "none"}


def _returns(values: Iterable[float], *, minimum: int = 2) -> np.ndarray:
    try:
        x = np.asarray(list(values), dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError("returns must be a finite one-dimensional numeric sequence") from exc
    if x.ndim != 1 or len(x) < minimum or not np.isfinite(x).all():
        raise ValueError(f"returns must contain at least {minimum} finite one-dimensional values")
    return x


def _sharpe(x: np.ndarray) -> float:
    sd = float(np.std(x, ddof=1))
    if not math.isfinite(sd) or sd <= 1e-15:
        raise ValueError("Sharpe ratio is undefined for zero-variance returns")
    return float(np.mean(x) / sd)


def bootstrap_confidence_interval(
    returns: Iterable[float], *, metric: str = "mean", confidence_level: float = 0.95,
    n_resamples: int = 2000, seed: int = 1729, method: str = "iid",
    block_length: int | None = None,
) -> BootstrapInterval:
    """Percentile bootstrap for mean or per-period Sharpe; blocks preserve local dependence."""
    x = _returns(returns)
    if metric not in {"mean", "sharpe"}:
        raise ValueError("metric must be 'mean' or 'sharpe'")
    if not isinstance(confidence_level, (int, float)) or isinstance(confidence_level, bool) or not 0 < confidence_level < 1:
        raise ValueError("confidence_level must be within (0, 1)")
    if isinstance(n_resamples, bool) or not isinstance(n_resamples, int) or n_resamples < 200:
        raise ValueError("n_resamples must be an integer >= 200")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer")
    if method not in {"iid", "moving_block"}:
        raise ValueError("method must be 'iid' or 'moving_block'")
    if method == "iid" and block_length is not None:
        raise ValueError("block_length is only valid for moving_block bootstrap")
    if method == "moving_block":
        if isinstance(block_length, bool) or not isinstance(block_length, int) or not 1 <= block_length <= len(x):
            raise ValueError("moving_block bootstrap requires 1 <= block_length <= sample size")
    statistic = np.mean if metric == "mean" else _sharpe
    estimate = float(statistic(x))
    rng = np.random.default_rng(seed)
    samples = np.empty(n_resamples, dtype=float)
    n = len(x)
    for i in range(n_resamples):
        if method == "iid":
            sample = x[rng.integers(0, n, size=n)]
        else:
            blocks_needed = math.ceil(n / block_length)
            starts = rng.integers(0, n - block_length + 1, size=blocks_needed)
            indices = np.concatenate([start + np.arange(block_length) for start in starts])[:n]
            sample = x[indices]
        samples[i] = statistic(sample)
    alpha = (1.0 - float(confidence_level)) / 2.0
    lower, upper = np.quantile(samples, [alpha, 1.0 - alpha])
    return BootstrapInterval(metric, estimate, float(lower), float(upper),
                             float(confidence_level), n_resamples, method, block_length, seed)


def adjust_p_values(p_values: Iterable[float], *, method: str = "holm") -> tuple[float, ...]:
    """Adjust caller-supplied p-values; never estimates p-values from summary metrics."""
    try:
        p = np.asarray(list(p_values), dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError("p_values must be a finite sequence in [0, 1]") from exc
    if p.ndim != 1 or len(p) == 0 or not np.isfinite(p).all() or ((p < 0) | (p > 1)).any():
        raise ValueError("p_values must be a non-empty finite sequence in [0, 1]")
    if method not in {"holm", "bonferroni", "bh_fdr"}:
        raise ValueError("method must be 'holm', 'bonferroni', or 'bh_fdr'")
    m = len(p)
    order = np.argsort(p, kind="stable")
    sorted_p = p[order]
    adjusted = np.empty(m, dtype=float)
    if method == "bonferroni":
        adjusted = np.minimum(1.0, p * m)
    elif method == "holm":
        running = 0.0
        for rank, idx in enumerate(order):
            running = max(running, (m - rank) * sorted_p[rank])
            adjusted[idx] = min(1.0, running)
    else:
        running = 1.0
        for rank in range(m - 1, -1, -1):
            running = min(running, sorted_p[rank] * m / (rank + 1))
            adjusted[order[rank]] = min(1.0, running)
    return tuple(float(v) for v in adjusted)


def deflated_sharpe_ratio(
    returns: Iterable[float], *, trials: int, benchmark_sharpe: float = 0.0,
) -> DeflatedSharpeReport:
    """PSR against an approximate expected-max-Sharpe hurdle for the supplied trial count."""
    x = _returns(returns, minimum=3)
    if isinstance(trials, bool) or not isinstance(trials, int) or trials < 1:
        raise ValueError("trials must be an integer >= 1")
    if not math.isfinite(float(benchmark_sharpe)):
        raise ValueError("benchmark_sharpe must be finite")
    sr = _sharpe(x)
    centered = x - np.mean(x)
    sd = float(np.std(x, ddof=0))
    skew = float(np.mean(centered ** 3) / sd ** 3)
    excess = float(np.mean(centered ** 4) / sd ** 4 - 3.0)
    variance_term = 1.0 - skew * sr + ((excess + 2.0) / 4.0) * sr * sr
    if not math.isfinite(variance_term) or variance_term <= 0:
        raise ValueError("PSR variance adjustment is non-positive; sample moments are not usable")
    se = math.sqrt(variance_term / (len(x) - 1))
    if trials == 1:
        expected_max = float(benchmark_sharpe)
    else:
        normal = NormalDist()
        gamma = 0.5772156649015329
        q1 = normal.inv_cdf(1.0 - 1.0 / trials)
        q2 = normal.inv_cdf(1.0 - 1.0 / (trials * math.e))
        expected_max = float(benchmark_sharpe) + se * ((1.0 - gamma) * q1 + gamma * q2)
    probability = NormalDist().cdf((sr - expected_max) / se)
    return DeflatedSharpeReport(
        sr, float(benchmark_sharpe), expected_max, float(probability), len(x), trials,
        skew, excess,
        ("returns are equally spaced and represent the declared evaluation unit",
         "trial count covers all materially explored strategy variants",
         "expected-maximum hurdle uses a normal-order-statistic approximation",
         "serial dependence is not corrected here; inspect block bootstrap and ESS separately"),
    )


def probability_of_backtest_overfitting(
    returns_by_period: Iterable[Iterable[float]], *, max_splits: int = 10000,
) -> PBOReport:
    """CSCV estimate using contiguous equal-sized blocks and the in-sample winner's OOS rank."""
    try:
        matrix = np.asarray(list(returns_by_period), dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError("returns_by_period must be a finite periods-by-candidates matrix") from exc
    if matrix.ndim != 2 or matrix.shape[0] < 8 or matrix.shape[1] < 2 or not np.isfinite(matrix).all():
        raise ValueError("PBO requires >=8 finite periods and >=2 candidates")
    if isinstance(max_splits, bool) or not isinstance(max_splits, int) or max_splits < 1:
        raise ValueError("max_splits must be an integer >= 1")
    periods, candidates = matrix.shape
    block_count = min(10, periods)
    block_count -= block_count % 2
    if block_count < 4:
        raise ValueError("PBO requires at least four partitions")
    blocks = np.array_split(np.arange(periods), block_count)
    if any(len(block) == 0 for block in blocks):
        raise ValueError("PBO partitions cannot be empty")
    split_indices = list(combinations(range(block_count), block_count // 2))
    if len(split_indices) > max_splits:
        raise ValueError("CSCV split count exceeds max_splits; raise the explicit limit")
    logits: list[float] = []
    for selected in split_indices:
        in_idx = np.concatenate([blocks[i] for i in selected])
        out_idx = np.concatenate([blocks[i] for i in range(block_count) if i not in selected])
        winner = int(np.argmax(np.mean(matrix[in_idx], axis=0)))
        oos_scores = np.mean(matrix[out_idx], axis=0)
        less = int(np.sum(oos_scores < oos_scores[winner]))
        equal = int(np.sum(oos_scores == oos_scores[winner]))
        percentile = (less + 0.5 * equal) / candidates
        clipped = min(1.0 - 1e-12, max(1e-12, percentile))
        logits.append(math.log(clipped / (1.0 - clipped)))
    pbo = sum(value < 0 for value in logits) / len(logits)
    ranks = [1.0 / (1.0 + math.exp(-value)) for value in logits]
    return PBOReport(float(pbo), len(logits), candidates, periods, float(np.median(ranks)),
                     ("rows are ordered, comparable evaluation periods",
                      "candidate columns are the complete materially explored universe",
                      "contiguous blocks are treated as the CSCV partition unit",
                      "returns should be net of realistic costs and free of look-ahead leakage"))


def estimate_effective_sample_size(
    returns: Iterable[float], *, sample_unit: str, max_lag: int | None = None,
) -> EffectiveSampleReport:
    """Approximate ESS from the initial-positive autocorrelation sequence."""
    x = _returns(returns)
    if not isinstance(sample_unit, str) or sample_unit not in {"independent_returns", "trades", "events", "observations"}:
        raise ValueError("sample_unit must identify the supplied independent evaluation unit")
    n = len(x)
    lag_limit = min(n - 1, int(math.sqrt(n))) if max_lag is None else max_lag
    if isinstance(lag_limit, bool) or not isinstance(lag_limit, int) or not 1 <= lag_limit < n:
        raise ValueError("max_lag must be an integer in [1, n-1]")
    centered = x - np.mean(x)
    denom = float(np.dot(centered, centered))
    if denom <= 1e-15:
        raise ValueError("effective sample size is undefined for constant returns")
    correlations = []
    for lag in range(1, lag_limit + 1):
        rho = float(np.dot(centered[:-lag], centered[lag:]) / denom)
        if rho <= 0:
            break
        correlations.append(rho)
    inflation = 1.0 + 2.0 * sum(correlations)
    ess = min(float(n), max(1.0, n / inflation))
    return EffectiveSampleReport(n, ess, ess / n, len(correlations), sample_unit,
                                 ("Bartlett-style initial-positive autocorrelation truncation",
                                  "ESS is a diagnostic approximation, not a count of independent trades",
                                  "the caller-supplied sample_unit is not independently verified"))
