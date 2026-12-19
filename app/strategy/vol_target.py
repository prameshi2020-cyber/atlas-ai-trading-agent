from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(slots=True, frozen=True)
class VolTargetDecision:
    target_weight: float
    realized_ann_vol: float | None
    raw_weight: float
    rebalanced: bool
    reason: str


class VolTargetOverlay:
    """
    Causal, unlevered LONG_ONLY volatility targeting overlay.

    - Target annualized volatility: 20% (0.20)
    - Lookback window: 30 daily returns (31 close prices)
    - Deadband: 5% (0.05) around current weight when rebalancing
    - Fail-closed: returns 0.0 weight on insufficient/invalid data or CLOSE/CASH
    """

    def __init__(
        self,
        *,
        target_ann_vol: float = 0.20,
        lookback_days: int = 30,
        deadband: float = 0.05,
        max_weight: float = 1.0,
        annualization_days: float = 365.0,
    ) -> None:
        if not math.isfinite(target_ann_vol) or target_ann_vol <= 0.0:
            raise ValueError("target_ann_vol must be finite and greater than zero")
        if lookback_days <= 1:
            raise ValueError("lookback_days must be greater than 1")
        if not math.isfinite(deadband) or deadband < 0.0:
            raise ValueError("deadband must be finite and non-negative")
        if not math.isfinite(max_weight) or max_weight <= 0.0 or max_weight > 1.0:
            raise ValueError("max_weight must be in (0.0, 1.0] for LONG_ONLY")
        if not math.isfinite(annualization_days) or annualization_days <= 0.0:
            raise ValueError("annualization_days must be greater than zero")

        self.target_ann_vol = float(target_ann_vol)
        self.lookback_days = int(lookback_days)
        self.deadband = float(deadband)
        self.max_weight = float(max_weight)
        self.annualization_days = float(annualization_days)

    @staticmethod
    def estimate_realized_ann_vol(
        closes: list[float],
        *,
        lookback_days: int = 30,
        annualization_days: float = 365.0,
    ) -> float | None:
        if len(closes) < lookback_days + 1:
            return None

        window = closes[-(lookback_days + 1) :]
        returns: list[float] = []
        for prev, curr in zip(window[:-1], window[1:]):
            if (
                isinstance(prev, bool)
                or isinstance(curr, bool)
                or not isinstance(prev, (int, float))
                or not isinstance(curr, (int, float))
                or not math.isfinite(prev)
                or not math.isfinite(curr)
                or prev <= 0.0
                or curr <= 0.0
            ):
                return None
            returns.append(math.log(float(curr) / float(prev)))

        n = len(returns)
        if n < 2:
            return None

        mean = sum(returns) / n
        variance = sum((r - mean) ** 2 for r in returns) / (n - 1)
        if not math.isfinite(variance) or variance <= 0.0:
            return None

        daily_vol = math.sqrt(variance)
        ann_vol = daily_vol * math.sqrt(annualization_days)
        if not math.isfinite(ann_vol) or ann_vol <= 0.0:
            return None
        return ann_vol

    def compute_target_weight(
        self,
        *,
        closes: list[float],
        signal_side: str,
        current_weight: float = 0.0,
    ) -> VolTargetDecision:
        if (
            isinstance(current_weight, bool)
            or not isinstance(current_weight, (int, float))
            or not math.isfinite(current_weight)
        ):
            return VolTargetDecision(0.0, None, 0.0, False, "invalid current_weight")

        clamped_current = max(0.0, min(self.max_weight, float(current_weight)))
        normalized_side = signal_side.strip().upper()

        if normalized_side in {"CLOSE", "FLAT"}:
            rebalanced = clamped_current > 0.0 if normalized_side == "CLOSE" else False
            return VolTargetDecision(
                target_weight=0.0 if normalized_side == "CLOSE" else clamped_current,
                realized_ann_vol=None,
                raw_weight=0.0,
                rebalanced=rebalanced,
                reason="exit to cash" if normalized_side == "CLOSE" else "hold flat/existing",
            )

        if normalized_side != "LONG":
            return VolTargetDecision(
                target_weight=0.0,
                realized_ann_vol=None,
                raw_weight=0.0,
                rebalanced=clamped_current > 0.0,
                reason="non-LONG signal rejected by LONG_ONLY policy",
            )

        realized_vol = self.estimate_realized_ann_vol(
            closes,
            lookback_days=self.lookback_days,
            annualization_days=self.annualization_days,
        )
        if realized_vol is None:
            return VolTargetDecision(
                target_weight=0.0,
                realized_ann_vol=None,
                raw_weight=0.0,
                rebalanced=False,
                reason="vol_target warmup or invalid returns (fail-closed)",
            )

        raw_weight = self.target_ann_vol / realized_vol
        clamped_target = max(0.0, min(self.max_weight, raw_weight))

        if abs(clamped_target - clamped_current) < self.deadband:
            return VolTargetDecision(
                target_weight=clamped_current,
                realized_ann_vol=realized_vol,
                raw_weight=raw_weight,
                rebalanced=False,
                reason="within deadband",
            )

        return VolTargetDecision(
            target_weight=clamped_target,
            realized_ann_vol=realized_vol,
            raw_weight=raw_weight,
            rebalanced=True,
            reason="vol_target rebalanced",
        )
