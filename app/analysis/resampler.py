"""
Causal OHLCV timeframe resampler for ATLAS.

Pure, deterministic, side-effect-free aggregation of 1m (or any source)
candles onto a coarser UTC-aligned timeframe. Strictly causal by
construction: rows are bucketed by UTC floor alignment and each output
bar aggregates only rows inside its own bucket, so appending future
candles can never alter an already-emitted complete bar.

Fail-closed input hygiene: unparseable/duplicate/out-of-order timestamps,
non-finite values, non-positive prices, negative volume, and broken OHLC
geometry are all rejected before any aggregation happens.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

import pandas as pd

_TIMEFRAME_RE = re.compile(r"^[1-9][0-9]*[mhdw]$")
_UNIT_SECONDS: dict[str, int] = {
    "m": 60,
    "h": 3_600,
    "d": 86_400,
    "w": 604_800,
}

OHLCV_COLUMNS: tuple[str, ...] = ("timestamp", "open", "high", "low", "close", "volume")
_NUMERIC_COLUMNS: tuple[str, ...] = ("open", "high", "low", "close", "volume")


def timeframe_to_seconds(timeframe: str) -> int:
    """Convert a timeframe like ``"15m"``/``"4h"`` to whole seconds."""
    if not isinstance(timeframe, str) or _TIMEFRAME_RE.match(timeframe) is None:
        raise ValueError(
            f"invalid timeframe {timeframe!r}; expected e.g. '1m', '15m', '1h', '4h', '1d'"
        )
    return int(timeframe[:-1]) * _UNIT_SECONDS[timeframe[-1]]


@dataclass(frozen=True, slots=True)
class ResampleResult:
    """Auditable output of one causal OHLCV resampling pass."""

    source_timeframe: str
    target_timeframe: str
    frame: pd.DataFrame
    input_rows: int
    output_rows: int
    dropped_incomplete_buckets: int


def resample_ohlcv(
    frame: pd.DataFrame,
    *,
    source_timeframe: str,
    target_timeframe: str,
    require_complete_buckets: bool = True,
) -> ResampleResult:
    """
    Aggregate ``frame`` from ``source_timeframe`` onto ``target_timeframe``.

    The target must be a strict, exact multiple of the source (no equal
    timeframe, no downsampling, no non-divisible multiples). Buckets are
    aligned to the UTC epoch floor (``timestamp.dt.floor``), so output
    bucket timestamps are exact multiples of the target interval.

    With ``require_complete_buckets=True`` (default), any bucket whose bar
    count differs from ``target_seconds // source_seconds`` -- partial
    leading/trailing buckets and buckets with internal gaps -- is dropped
    and counted in ``dropped_incomplete_buckets``.

    The input frame is never mutated.
    """
    if not isinstance(frame, pd.DataFrame):
        raise TypeError("frame must be a pandas DataFrame")

    missing = [column for column in OHLCV_COLUMNS if column not in frame.columns]
    if missing:
        raise ValueError(f"frame missing required columns: {missing}")

    source_seconds = timeframe_to_seconds(source_timeframe)
    target_seconds = timeframe_to_seconds(target_timeframe)

    if target_seconds <= source_seconds:
        raise ValueError(
            "target_timeframe must be greater than source_timeframe; "
            f"got {source_timeframe!r} -> {target_timeframe!r}"
        )
    if target_seconds % source_seconds != 0:
        raise ValueError(
            "target_timeframe must be an exact multiple of source_timeframe; "
            f"got {source_timeframe!r} -> {target_timeframe!r}"
        )

    if frame.empty:
        raise ValueError("frame cannot be empty")

    work = frame.loc[:, list(OHLCV_COLUMNS)].copy()

    timestamps = pd.to_datetime(work["timestamp"], utc=True, errors="coerce")
    if timestamps.isna().any():
        raise ValueError("frame contains unparseable timestamps")
    if timestamps.duplicated().any():
        raise ValueError("frame contains duplicate timestamps")
    if not timestamps.is_monotonic_increasing:
        raise ValueError("frame timestamps must be strictly increasing")
    work["timestamp"] = timestamps

    for column in _NUMERIC_COLUMNS:
        numeric = pd.to_numeric(work[column], errors="coerce")
        if numeric.isna().any() or not numeric.map(math.isfinite).all():
            raise ValueError(
                f"column {column!r} contains NaN, inf, or non-numeric values"
            )
        work[column] = numeric.astype(float)

    opens = work["open"]
    highs = work["high"]
    lows = work["low"]
    closes = work["close"]
    volumes = work["volume"]

    if (
        (opens <= 0).any()
        or (highs <= 0).any()
        or (lows <= 0).any()
        or (closes <= 0).any()
    ):
        raise ValueError("OHLC prices must be positive")

    if (volumes < 0).any():
        raise ValueError("volume cannot be negative")

    if (
        (highs < opens).any()
        or (highs < closes).any()
        or (lows > opens).any()
        or (lows > closes).any()
        or (highs < lows).any()
    ):
        raise ValueError(
            "broken OHLC geometry: high/low must bound open/close on every bar"
        )

    expected_count = target_seconds // source_seconds

    work["bucket"] = work["timestamp"].dt.floor(f"{target_seconds}s")

    aggregated = (
        work.groupby("bucket", sort=True)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
            bar_count=("close", "size"),
        )
        .reset_index()
    )

    total_buckets = len(aggregated)

    if require_complete_buckets:
        aggregated = aggregated.loc[
            aggregated["bar_count"] == expected_count
        ].copy()

    dropped_incomplete = total_buckets - len(aggregated)

    output = (
        aggregated.rename(columns={"bucket": "timestamp"})[
            ["timestamp", "open", "high", "low", "close", "volume"]
        ]
        .reset_index(drop=True)
    )

    return ResampleResult(
        source_timeframe=source_timeframe,
        target_timeframe=target_timeframe,
        frame=output,
        input_rows=len(frame),
        output_rows=len(output),
        dropped_incomplete_buckets=dropped_incomplete,
    )
