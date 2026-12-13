"""
Multi-asset market history validation, ordered chunk concatenation, and
causal timeframe/regime inspection for ATLAS research.

Architecture guarantees:
- Strictly read-only on trading & risk subsystems: never imports
  ``app.trading``, ``app.risk``, or ``app.strategy``, and never writes to
  ``data/atlas.db``.
- Fail-closed & deterministic: enforces UTC timestamps, positive prices,
  valid OHLC geometry, non-overlapping or explicitly stitched chunk
  boundaries, and safe fallback when resampled/post-warmup bars are
  insufficient.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import math
from typing import Any, Literal

import pandas as pd

from app.analysis.indicators import calculate_indicators, drop_warmup_rows
from app.analysis.regime import RegimeConfig, RegimeSnapshot, classify_regime
from app.analysis.resampler import OHLCV_COLUMNS, ResampleResult, resample_ohlcv
from app.analysis.research_gate import DataQualityConfig, DataQualityReport, validate_ohlcv_frame

AssetClass = Literal["CRYPTO", "FX", "GOLD", "STOCKS"]
VALID_ASSET_CLASSES: tuple[AssetClass, ...] = ("CRYPTO", "FX", "GOLD", "STOCKS")


@dataclass(frozen=True, slots=True)
class AssetInstrumentSpec:
    """Metadata specification for a multi-asset research instrument."""

    symbol: str
    asset_class: AssetClass
    native_timeframe: str = "1m"
    provider: str = "local"

    def __post_init__(self) -> None:
        sym = str(self.symbol).strip().upper()
        if not sym:
            raise ValueError("symbol cannot be empty")
        if self.asset_class not in VALID_ASSET_CLASSES:
            raise ValueError(
                f"unsupported asset_class {self.asset_class!r}; expected one of {VALID_ASSET_CLASSES}"
            )
        tf = str(self.native_timeframe).strip()
        if not tf:
            raise ValueError("native_timeframe cannot be empty")
        prov = str(self.provider).strip()
        if not prov:
            raise ValueError("provider cannot be empty")
        object.__setattr__(self, "symbol", sym)
        object.__setattr__(self, "native_timeframe", tf)
        object.__setattr__(self, "provider", prov)


@dataclass(frozen=True, slots=True)
class MultiAssetHistoryBundle:
    """Validated, causally stitched OHLCV bundle with optional regime & resample info."""

    spec: AssetInstrumentSpec
    timeframe: str
    frame: pd.DataFrame
    quality: DataQualityReport
    chunk_count: int
    dropped_duplicate_rows: int
    resample_result: ResampleResult | None = None
    regime: RegimeSnapshot | None = None

    @property
    def row_count(self) -> int:
        return int(len(self.frame))

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.spec.symbol,
            "asset_class": self.spec.asset_class,
            "provider": self.spec.provider,
            "timeframe": self.timeframe,
            "row_count": self.row_count,
            "chunk_count": self.chunk_count,
            "dropped_duplicate_rows": self.dropped_duplicate_rows,
            "quality_passed": self.quality.passed,
            "quality_issues": list(self.quality.issues),
            "resampled_to": (
                self.resample_result.target_timeframe
                if self.resample_result is not None
                else None
            ),
            "dropped_incomplete_buckets": (
                self.resample_result.dropped_incomplete_buckets
                if self.resample_result is not None
                else 0
            ),
            "regime": self.regime.to_dict() if self.regime is not None else None,
        }


def stitch_history_chunks(
    chunks: Sequence[pd.DataFrame],
    *,
    allow_overlap_dedup: bool = True,
) -> tuple[pd.DataFrame, int]:
    """
    Combine ordered OHLCV chunks (e.g. multi-page historical slices) into a
    single strictly increasing UTC DataFrame without mutating callers.

    Fails closed on non-sequence/empty chunk inputs, missing OHLCV columns,
    non-monotonic chunks when overlap deduplication is disabled, or conflicting
    rows at identical timestamps.
    """
    if isinstance(chunks, (str, bytes)) or not isinstance(chunks, Sequence):
        raise TypeError("chunks must be a non-string sequence of DataFrames")

    chunk_list = list(chunks)
    if not chunk_list:
        raise ValueError("chunks cannot be empty")

    normalized_parts: list[pd.DataFrame] = []
    for idx, part in enumerate(chunk_list):
        if not isinstance(part, pd.DataFrame):
            raise TypeError(f"chunk[{idx}] must be a pandas DataFrame")
        missing = [col for col in OHLCV_COLUMNS if col not in part.columns]
        if missing:
            raise ValueError(f"chunk[{idx}] missing required columns: {missing}")
        if part.empty:
            continue

        work = part.loc[:, list(OHLCV_COLUMNS)].copy()
        ts = pd.to_datetime(work["timestamp"], utc=True, errors="coerce")
        if ts.isna().any():
            raise ValueError(f"chunk[{idx}] contains invalid or NaT timestamps")
        work["timestamp"] = ts

        for num_col in ("open", "high", "low", "close", "volume"):
            numeric = pd.to_numeric(work[num_col], errors="coerce")
            if numeric.isna().any() or not numeric.map(math.isfinite).all():
                raise ValueError(f"chunk[{idx}] column {num_col!r} contains non-finite values")
            work[num_col] = numeric.astype(float)

        if not work["timestamp"].is_monotonic_increasing:
            raise ValueError(f"chunk[{idx}] timestamps must be non-decreasing")

        normalized_parts.append(work)

    if not normalized_parts:
        raise ValueError("all history chunks are empty")

    combined = pd.concat(normalized_parts, ignore_index=True)
    dup_mask = combined.duplicated(subset=["timestamp"], keep="first")
    dropped_dups = int(dup_mask.sum())

    if dropped_dups > 0 and not allow_overlap_dedup:
        raise ValueError("overlapping timestamps found while allow_overlap_dedup=False")

    if dropped_dups > 0:
        # Reject conflicting values on duplicate timestamps instead of silently picking one
        for col in ("open", "high", "low", "close", "volume"):
            grouped = combined.groupby("timestamp", sort=False)[col].nunique()
            if (grouped > 1).any():
                raise ValueError(f"conflicting values across duplicate timestamps in column {col!r}")
        combined = combined.loc[~dup_mask].copy()

    if not combined["timestamp"].is_monotonic_increasing:
        raise ValueError("stitched chunk timestamps are not strictly increasing")

    result = combined.loc[:, list(OHLCV_COLUMNS)].reset_index(drop=True)
    return result, dropped_dups


def build_multi_asset_bundle(
    *,
    spec: AssetInstrumentSpec,
    chunks: Sequence[pd.DataFrame],
    resample_to: str | None = None,
    quality_config: DataQualityConfig | None = None,
    regime_config: RegimeConfig | None = None,
    compute_regime: bool = True,
) -> MultiAssetHistoryBundle:
    """
    Validate, optionally resample, and inspect market regime for a multi-asset
    historical series without touching live trading or risk state.
    """
    if not isinstance(spec, AssetInstrumentSpec):
        raise TypeError("spec must be an AssetInstrumentSpec")

    stitched, dropped_dups = stitch_history_chunks(chunks, allow_overlap_dedup=True)
    active_tf = spec.native_timeframe
    resample_res: ResampleResult | None = None
    working = stitched

    if resample_to is not None:
        target = resample_to.strip()
        resample_res = resample_ohlcv(
            stitched,
            source_timeframe=spec.native_timeframe,
            target_timeframe=target,
            require_complete_buckets=True,
        )
        working = resample_res.frame
        active_tf = target

    cleaned, quality = validate_ohlcv_frame(
        working,
        symbol=spec.symbol,
        timeframe=active_tf,
        config=quality_config,
    )

    regime_snap: RegimeSnapshot | None = None
    if compute_regime and quality.passed and not cleaned.empty:
        featured = drop_warmup_rows(calculate_indicators(cleaned))
        if not featured.empty:
            try:
                regime_snap = classify_regime(featured, config=regime_config)
            except ValueError:
                regime_snap = None

    return MultiAssetHistoryBundle(
        spec=spec,
        timeframe=active_tf,
        frame=cleaned,
        quality=quality,
        chunk_count=len(chunks),
        dropped_duplicate_rows=dropped_dups,
        resample_result=resample_res,
        regime=regime_snap,
    )