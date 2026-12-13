"""
Offline CSV & JSON OHLCV history loader and multi-asset bundle builder for ATLAS.

Architecture guarantees:
- Strictly offline and read-only on trading/risk subsystems: NEVER imports
  ``app.trading``, ``app.risk``, ``app.strategy``, or network clients, and
  NEVER reads from or writes to ``data/atlas.db`` or any SQLite database.
- Fail-closed & deterministic: normalizes common timestamp/OHLCV column aliases
  to UTC ``OHLCV_COLUMNS``, rejects missing/ambiguous columns, non-finite or
  non-positive prices, negative volume, out-of-order timestamps (unless
  ``sort_timestamps=True`` is explicitly requested), and unsupported extensions.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
from typing import Any

import pandas as pd

from app.analysis.multi_asset_history import (
    VALID_ASSET_CLASSES,
    AssetClass,
    AssetInstrumentSpec,
    MultiAssetHistoryBundle,
    build_multi_asset_bundle,
)
from app.analysis.multi_asset_report import MultiAssetComparisonReport, build_multi_asset_report
from app.analysis.regime import RegimeConfig
from app.analysis.resampler import OHLCV_COLUMNS
from app.analysis.research_gate import DataQualityConfig

SUPPORTED_EXTENSIONS: tuple[str, ...] = (".csv", ".json")
FORBIDDEN_DB_SUFFIXES: tuple[str, ...] = (".db", ".sqlite", ".sqlite3")

_COLUMN_ALIASES: dict[str, str] = {
    "timestamp": "timestamp",
    "time": "timestamp",
    "date": "timestamp",
    "datetime": "timestamp",
    "open_time": "timestamp",
    "ts": "timestamp",
    "open": "open",
    "o": "open",
    "high": "high",
    "h": "high",
    "low": "low",
    "l": "low",
    "close": "close",
    "c": "close",
    "volume": "volume",
    "vol": "volume",
    "v": "volume",
    "tick_volume": "volume",
}


def _validate_readable_history_path(path: str | Path) -> Path:
    if isinstance(path, (str, Path)):
        raw_str = str(path).strip()
        if not raw_str:
            raise ValueError("file path cannot be empty")
        resolved = Path(raw_str)
    else:
        raise TypeError("path must be a str or pathlib.Path")

    suffix = resolved.suffix.lower()
    if suffix in FORBIDDEN_DB_SUFFIXES:
        raise ValueError(f"refusing to read database file as OHLCV history: {resolved}")
    if suffix not in SUPPORTED_EXTENSIONS:
        raise ValueError(
            f"unsupported file extension {suffix!r} for {resolved}; expected one of {SUPPORTED_EXTENSIONS}"
        )
    if not resolved.exists():
        raise FileNotFoundError(f"history file not found: {resolved}")
    if not resolved.is_file():
        raise ValueError(f"history path is not a regular file: {resolved}")
    return resolved


def _parse_timestamps_to_utc(series: pd.Series, *, source_label: str) -> pd.Series:
    if series.isna().any():
        raise ValueError(f"{source_label}: timestamp column contains null/NaN values")

    # Detect numeric Unix epoch timestamps (seconds, ms, us, ns)
    numeric = pd.to_numeric(series, errors="coerce")
    if not numeric.isna().any():
        if not numeric.map(math.isfinite).all():
            raise ValueError(f"{source_label}: numeric timestamps must be finite")
        max_abs = float(numeric.abs().max())
        if max_abs >= 1e17:
            unit = "ns"
        elif max_abs >= 1e14:
            unit = "us"
        elif max_abs >= 1e11:
            unit = "ms"
        else:
            unit = "s"
        parsed = pd.to_datetime(numeric, unit=unit, utc=True, errors="coerce")
    else:
        parsed = pd.to_datetime(series, utc=True, errors="coerce")

    if parsed.isna().any():
        raise ValueError(f"{source_label}: timestamp column contains unparseable values")
    return parsed


def _normalize_raw_dataframe(raw_df: pd.DataFrame, *, source_label: str, sort_timestamps: bool) -> pd.DataFrame:
    if raw_df.empty:
        raise ValueError(f"{source_label}: file contains zero rows")

    rename_map: dict[str, str] = {}
    seen_targets: dict[str, str] = {}
    for orig_col in raw_df.columns:
        key = str(orig_col).strip().lower()
        canonical = _COLUMN_ALIASES.get(key)
        if canonical is None:
            continue
        if canonical in seen_targets:
            raise ValueError(
                f"{source_label}: ambiguous columns {seen_targets[canonical]!r} and {orig_col!r} "
                f"both map to {canonical!r}"
            )
        seen_targets[canonical] = str(orig_col)
        rename_map[str(orig_col)] = canonical

    missing = [col for col in OHLCV_COLUMNS if col not in seen_targets]
    if missing:
        raise ValueError(f"{source_label}: missing required OHLCV columns {missing}")

    work = raw_df.rename(columns=rename_map).loc[:, list(OHLCV_COLUMNS)].copy()
    work["timestamp"] = _parse_timestamps_to_utc(work["timestamp"], source_label=source_label)

    for price_col in ("open", "high", "low", "close"):
        nums = pd.to_numeric(work[price_col], errors="coerce")
        if nums.isna().any() or not nums.map(math.isfinite).all():
            raise ValueError(f"{source_label}: column {price_col!r} contains non-finite or missing values")
        if (nums <= 0.0).any():
            raise ValueError(f"{source_label}: column {price_col!r} contains non-positive prices")
        work[price_col] = nums.astype(float)

    vols = pd.to_numeric(work["volume"], errors="coerce")
    if vols.isna().any() or not vols.map(math.isfinite).all():
        raise ValueError(f"{source_label}: column 'volume' contains non-finite or missing values")
    if (vols < 0.0).any():
        raise ValueError(f"{source_label}: column 'volume' contains negative values")
    work["volume"] = vols.astype(float)

    if sort_timestamps:
        work = work.sort_values("timestamp", ascending=True, kind="mergesort").reset_index(drop=True)
    elif not work["timestamp"].is_monotonic_increasing:
        raise ValueError(
            f"{source_label}: timestamps are not monotonic increasing (pass sort_timestamps=True to sort)"
        )

    return work.loc[:, list(OHLCV_COLUMNS)].reset_index(drop=True)


def _read_json_records(resolved: Path) -> pd.DataFrame:
    try:
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{resolved}: invalid JSON syntax ({exc})") from exc

    records: Any = None
    if isinstance(payload, list):
        records = payload
    elif isinstance(payload, dict):
        for key in ("candles", "data", "rows", "ohlcv"):
            if isinstance(payload.get(key), list):
                records = payload[key]
                break

    if records is None:
        raise ValueError(
            f"{resolved}: JSON root must be a list of candle objects or a dict containing 'candles'/'data'/'rows'"
        )
    if not records:
        raise ValueError(f"{resolved}: JSON candle list is empty")
    if not all(isinstance(item, dict) for item in records):
        raise ValueError(f"{resolved}: every JSON candle entry must be an object/dict")

    return pd.DataFrame(records)


def load_ohlcv_file(
    path: str | Path,
    *,
    sort_timestamps: bool = False,
) -> pd.DataFrame:
    """
    Load and validate a single local ``.csv`` or ``.json`` OHLCV history file
    into a normalized UTC DataFrame with ``OHLCV_COLUMNS``.
    """
    resolved = _validate_readable_history_path(path)
    suffix = resolved.suffix.lower()

    if suffix == ".csv":
        try:
            raw_df = pd.read_csv(resolved)
        except Exception as exc:
            raise ValueError(f"{resolved}: failed to parse CSV ({exc})") from exc
    else:
        raw_df = _read_json_records(resolved)

    return _normalize_raw_dataframe(
        raw_df,
        source_label=resolved.name,
        sort_timestamps=sort_timestamps,
    )


def load_multi_asset_bundle_from_files(
    *,
    spec: AssetInstrumentSpec,
    file_paths: Sequence[str | Path],
    resample_to: str | None = None,
    sort_timestamps: bool = False,
    quality_config: DataQualityConfig | None = None,
    regime_config: RegimeConfig | None = None,
    compute_regime: bool = True,
) -> MultiAssetHistoryBundle:
    """
    Load one or more ordered CSV/JSON history files for a single instrument
    and build a validated ``MultiAssetHistoryBundle``.
    """
    if isinstance(file_paths, (str, Path)) or not isinstance(file_paths, Sequence):
        raise TypeError("file_paths must be a sequence of file paths")
    paths = list(file_paths)
    if not paths:
        raise ValueError("file_paths cannot be empty")

    chunks = [load_ohlcv_file(p, sort_timestamps=sort_timestamps) for p in paths]
    return build_multi_asset_bundle(
        spec=spec,
        chunks=chunks,
        resample_to=resample_to,
        quality_config=quality_config,
        regime_config=regime_config,
        compute_regime=compute_regime,
    )


def _parse_cli_asset_arg(raw: str) -> tuple[AssetInstrumentSpec, list[Path]]:
    parts = raw.split(":", 3)
    if len(parts) != 4:
        raise ValueError(
            f"invalid --asset specification {raw!r}; expected SYMBOL:ASSET_CLASS:TIMEFRAME:PATH1[,PATH2...]"
        )
    symbol, asset_class_raw, timeframe, paths_blob = parts
    asset_class = asset_class_raw.strip().upper()
    if asset_class not in VALID_ASSET_CLASSES:
        raise ValueError(
            f"invalid asset class {asset_class_raw!r} in --asset; expected one of {VALID_ASSET_CLASSES}"
        )
    raw_paths = [p.strip() for p in paths_blob.split(",") if p.strip()]
    if not raw_paths:
        raise ValueError(f"no file paths provided in --asset {raw!r}")

    spec = AssetInstrumentSpec(
        symbol=symbol.strip().upper(),
        asset_class=asset_class,  # type: ignore[arg-type]
        native_timeframe=timeframe.strip(),
        provider="local_file",
    )
    return spec, [Path(p) for p in raw_paths]


def build_report_from_cli_specs(
    *,
    asset_specs: Sequence[str],
    resample_to: str | None = None,
    sort_timestamps: bool = False,
    generated_at: datetime | None = None,
) -> MultiAssetComparisonReport:
    if not asset_specs:
        raise ValueError("at least one --asset specification is required")

    bundles: list[MultiAssetHistoryBundle] = []
    for raw_spec in asset_specs:
        spec, paths = _parse_cli_asset_arg(raw_spec)
        bundles.append(
            load_multi_asset_bundle_from_files(
                spec=spec,
                file_paths=paths,
                resample_to=resample_to,
                sort_timestamps=sort_timestamps,
            )
        )

    return build_multi_asset_report(
        bundles,
        generated_at=generated_at or datetime.now(timezone.utc),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="ATLAS offline multi-asset CSV/JSON history loader & comparison report."
    )
    parser.add_argument(
        "--asset",
        action="append",
        required=True,
        help="Instrument spec as SYMBOL:ASSET_CLASS:TIMEFRAME:PATH1[,PATH2...] "
        "(ASSET_CLASS in CRYPTO, FX, GOLD, STOCKS).",
    )
    parser.add_argument(
        "--resample-to",
        default=None,
        help="Optional target timeframe (e.g. 5m, 15m, 1h).",
    )
    parser.add_argument(
        "--sort-timestamps",
        action="store_true",
        help="Sort rows by timestamp ascending before stitching.",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Output format (default: markdown).",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional output file path (.md or .json); refuses database paths.",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)
    report = build_report_from_cli_specs(
        asset_specs=args.asset,
        resample_to=args.resample_to,
        sort_timestamps=args.sort_timestamps,
    )

    rendered = (
        json.dumps(report.to_dict(), indent=2, allow_nan=False)
        if args.format == "json"
        else report.format_markdown_table()
    )

    if args.output:
        out_path = Path(args.output)
        if out_path.suffix.lower() in FORBIDDEN_DB_SUFFIXES:
            raise ValueError(f"refusing to write report into database path: {out_path}")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")

    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))