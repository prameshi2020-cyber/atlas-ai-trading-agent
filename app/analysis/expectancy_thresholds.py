from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ThresholdScenario:
    payoff_ratio: float
    avg_win: float
    avg_loss: float
    min_win_rate: float


def min_win_rate_for_breakeven(avg_win: float, avg_loss: float) -> float:
    """Return the minimum win rate p in (0, 1] needed for expectancy >= 0."""
    if avg_win <= 0.0 or avg_loss <= 0.0:
        raise ValueError("avg_win and avg_loss must be positive")
    return avg_loss / (avg_win + avg_loss)


def required_avg_win_for_win_rate(target_win_rate: float, avg_loss: float) -> float:
    """Return minimum average winning trade W needed for expectancy >= 0 at target_win_rate."""
    if not (0.0 < target_win_rate < 1.0):
        raise ValueError("target_win_rate must be strictly between 0 and 1")
    if avg_loss <= 0.0:
        raise ValueError("avg_loss must be positive")
    return avg_loss * (1.0 - target_win_rate) / target_win_rate


def build_ratio_scenarios(
    avg_loss: float,
    ratios: tuple[float, ...] = (0.5, 1.0, 1.5, 2.0, 2.5, 3.0),
) -> list[ThresholdScenario]:
    """Build break-even win-rate scenarios across payoff ratios (W / L)."""
    if avg_loss <= 0.0:
        raise ValueError("avg_loss must be positive")
    out: list[ThresholdScenario] = []
    for r in ratios:
        if r <= 0.0:
            raise ValueError("payoff ratio must be positive")
        w = avg_loss * r
        out.append(
            ThresholdScenario(
                payoff_ratio=r,
                avg_win=w,
                avg_loss=avg_loss,
                min_win_rate=min_win_rate_for_breakeven(w, avg_loss),
            )
        )
    return out
