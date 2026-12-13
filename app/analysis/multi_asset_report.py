"""
Multi-asset comparative regime & volatility report generator for ATLAS.

Architecture guarantees:
- Strictly advisory and read-only: NEVER imports ``app.trading``,
  ``app.risk``, or ``app.strategy``, and NEVER writes to ``data/atlas.db``.
- Fail-closed & deterministic: missing regimes, failed data quality gates,
  or non-finite metrics are surfaced explicitly as ``UNAVAILABLE`` / ``None``
  rather than fabricated values.
- Strict JSON serialization (``allow_nan=False`` compatible) and Markdown
  table rendering for cross-asset inspection (CRYPTO, GOLD, FX, STOCKS).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import math
from typing import Any

from app.analysis.multi_asset_history import MultiAssetHistoryBundle


def _finite_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    return num if math.isfinite(num) else None


@dataclass(frozen=True, slots=True)
class MultiAssetAssetRow:
    """Normalized comparison row for one multi-asset history bundle."""

    symbol: str
    asset_class: str
    timeframe: str
    row_count: int
    quality_passed: bool
    regime: str
    trend_direction: str
    atr_pct: float | None
    volatility_pct: float | None
    ema_spread_pct: float | None
    price_vs_sma50_pct: float | None
    issues: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "asset_class": self.asset_class,
            "timeframe": self.timeframe,
            "row_count": self.row_count,
            "quality_passed": self.quality_passed,
            "regime": self.regime,
            "trend_direction": self.trend_direction,
            "atr_pct": round(self.atr_pct, 4) if self.atr_pct is not None else None,
            "volatility_pct": round(self.volatility_pct, 4) if self.volatility_pct is not None else None,
            "ema_spread_pct": round(self.ema_spread_pct, 4) if self.ema_spread_pct is not None else None,
            "price_vs_sma50_pct": (
                round(self.price_vs_sma50_pct, 4) if self.price_vs_sma50_pct is not None else None
            ),
            "issues": list(self.issues),
        }


@dataclass(frozen=True, slots=True)
class MultiAssetComparisonReport:
    """Deterministic cross-asset summary across CRYPTO, GOLD, FX, and STOCKS."""

    generated_at: datetime
    rows: tuple[MultiAssetAssetRow, ...]
    asset_class_counts: dict[str, int]
    regime_counts: dict[str, int]
    quality_passed_count: int
    total_assets: int
    highest_volatility_symbol: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at.isoformat(),
            "summary": {
                "total_assets": self.total_assets,
                "quality_passed_count": self.quality_passed_count,
                "highest_volatility_symbol": self.highest_volatility_symbol,
                "asset_class_counts": dict(self.asset_class_counts),
                "regime_counts": dict(self.regime_counts),
            },
            "rows": [row.to_dict() for row in self.rows],
        }

    def format_markdown_table(self) -> str:
        lines = [
            "# ATLAS Multi-Asset Regime & Volatility Comparison",
            f"Generated at: `{self.generated_at.isoformat()}` | "
            f"Quality passed: **{self.quality_passed_count}/{self.total_assets}** | "
            f"Highest volatility: **{self.highest_volatility_symbol or 'n/a'}**",
            "",
            "| Symbol | Asset Class | TF | Rows | Quality | Regime | Trend | ATR % | Vol % | EMA Spread % |",
            "| :--- | :--- | :--- | ---: | :---: | :--- | :--- | ---: | ---: | ---: |",
        ]
        for row in self.rows:
            atr = f"{row.atr_pct:.2f}" if row.atr_pct is not None else "n/a"
            vol = f"{row.volatility_pct:.2f}" if row.volatility_pct is not None else "n/a"
            ema = f"{row.ema_spread_pct:+.3f}" if row.ema_spread_pct is not None else "n/a"
            qual = "PASS" if row.quality_passed else "BLOCKED"
            lines.append(
                f"| `{row.symbol}` | {row.asset_class} | {row.timeframe} | {row.row_count} | "
                f"{qual} | {row.regime} | {row.trend_direction} | {atr} | {vol} | {ema} |"
            )
        return "\n".join(lines)


def build_multi_asset_report(
    bundles: Sequence[MultiAssetHistoryBundle],
    *,
    generated_at: datetime | None = None,
) -> MultiAssetComparisonReport:
    """
    Build a deterministic cross-asset comparison report from validated
    ``MultiAssetHistoryBundle`` instances.
    """
    if isinstance(bundles, (str, bytes)) or not isinstance(bundles, Sequence):
        raise TypeError("bundles must be a sequence of MultiAssetHistoryBundle objects")
    if not bundles:
        raise ValueError("bundles cannot be empty")

    now = generated_at or datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("generated_at must be a timezone-aware datetime")

    extracted: list[MultiAssetAssetRow] = []
    for idx, bundle in enumerate(bundles):
        if not isinstance(bundle, MultiAssetHistoryBundle):
            raise TypeError(f"bundles[{idx}] must be a MultiAssetHistoryBundle")

        qual_ok = bool(bundle.quality.passed)
        snap = bundle.regime if qual_ok else None

        if snap is not None:
            atr_pct = _finite_or_none(snap.atr_pct)
            vol_pct = _finite_or_none(snap.volatility_pct)
            ema_spread = _finite_or_none(snap.ema_spread_pct)
            sma50_dist = _finite_or_none(snap.price_vs_sma50_pct)
            if atr_pct is None or vol_pct is None or ema_spread is None or sma50_dist is None:
                regime_label = "UNAVAILABLE"
                trend_label = "UNAVAILABLE"
                atr_pct = vol_pct = ema_spread = sma50_dist = None
            else:
                regime_label = snap.regime
                trend_label = snap.trend_direction
        else:
            regime_label = "UNAVAILABLE"
            trend_label = "UNAVAILABLE"
            atr_pct = vol_pct = ema_spread = sma50_dist = None

        extracted.append(
            MultiAssetAssetRow(
                symbol=bundle.spec.symbol,
                asset_class=bundle.spec.asset_class,
                timeframe=bundle.timeframe,
                row_count=bundle.row_count,
                quality_passed=qual_ok,
                regime=regime_label,
                trend_direction=trend_label,
                atr_pct=atr_pct,
                volatility_pct=vol_pct,
                ema_spread_pct=ema_spread,
                price_vs_sma50_pct=sma50_dist,
                issues=tuple(bundle.quality.issues),
            )
        )

    # Deterministic ordering: quality_passed desc, volatility desc (None last), symbol asc
    sorted_rows = tuple(
        sorted(
            extracted,
            key=lambda r: (
                not r.quality_passed,
                r.volatility_pct is None,
                -(r.volatility_pct if r.volatility_pct is not None else 0.0),
                r.symbol,
            ),
        )
    )

    asset_class_counts: dict[str, int] = {}
    regime_counts: dict[str, int] = {}
    for row in sorted_rows:
        asset_class_counts[row.asset_class] = asset_class_counts.get(row.asset_class, 0) + 1
        regime_counts[row.regime] = regime_counts.get(row.regime, 0) + 1

    valid_vol_rows = [r for r in sorted_rows if r.quality_passed and r.volatility_pct is not None]
    highest_vol_sym = valid_vol_rows[0].symbol if valid_vol_rows else None

    return MultiAssetComparisonReport(
        generated_at=now,
        rows=sorted_rows,
        asset_class_counts=asset_class_counts,
        regime_counts=regime_counts,
        quality_passed_count=sum(1 for r in sorted_rows if r.quality_passed),
        total_assets=len(sorted_rows),
        highest_volatility_symbol=highest_vol_sym,
    )