"""Build a transparent Phase H input manifest from archived local OHLCV CSVs.

This module computes data lineage fingerprints and descriptive return diagnostics.
It deliberately does not assert point-in-time vintage verification, source identity,
pre-registration, untouched holdout status, or completed walk-forward validation.
"""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import math
from pathlib import Path
from typing import Any, Sequence

from app.analysis.snapshot_provenance import (
    find_registered_snapshot,
    load_snapshot_registry,
)

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_DIR = ROOT / "data" / "research_ohlcv_ext"
DEFAULT_OUTPUT = ROOT / "reports" / "research" / "phase_h_input_latest.json"
DEFAULT_SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "PAXGUSDT")


def _load_ohlcv(path: Path) -> tuple[list[datetime], list[float], int, int, float, bytes]:
    timestamps: list[datetime] = []
    closes: list[float] = []
    missing = 0
    cells = 0
    file_bytes = path.read_bytes()
    decoded = file_bytes.decode("utf-8-sig")
    with io.StringIO(decoded, newline="") as handle:
        reader = csv.DictReader(handle)
        required = {"timestamp", "open", "high", "low", "close", "volume"}
        if not required.issubset(set(reader.fieldnames or [])):
            raise ValueError(f"{path.name} must contain columns: {', '.join(sorted(required))}")
        previous: datetime | None = None
        out_of_order = 0
        for line, row in enumerate(reader, start=2):
            cells += len(required)
            for key in required:
                if row.get(key) is None or not str(row[key]).strip():
                    missing += 1
            raw_ts = str(row.get("timestamp") or "").strip()
            try:
                stamp = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError(f"{path.name}:{line} has an invalid timestamp") from exc
            if stamp.tzinfo is None or stamp.utcoffset() is None:
                raise ValueError(f"{path.name}:{line} timestamp must include a timezone")
            stamp = stamp.astimezone(timezone.utc)
            if previous is not None and stamp <= previous:
                out_of_order += 1
            previous = stamp
            try:
                close = float(row["close"])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{path.name}:{line} close is not numeric") from exc
            if not math.isfinite(close) or close <= 0:
                raise ValueError(f"{path.name}:{line} close must be finite and positive")
            timestamps.append(stamp)
            closes.append(close)
    if len(timestamps) < 300:
        raise ValueError(f"{path.name} has fewer than 300 observations")
    if out_of_order:
        raise ValueError(f"{path.name} has {out_of_order} non-increasing timestamp transitions")
    if len(set(timestamps)) != len(timestamps):
        raise ValueError(f"{path.name} has duplicate timestamps")
    missing_ratio = missing / cells if cells else 1.0
    return timestamps, closes, 0, out_of_order, missing_ratio, file_bytes


def _lineage(path: Path, symbol: str, timestamps: list[datetime],
             closes: list[float], missing_ratio: float, file_bytes: bytes,
             registered_snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    digest = hashlib.sha256(file_bytes).hexdigest()
    if registered_snapshot is not None:
        retrieved = datetime.fromisoformat(registered_snapshot["registered_at_utc"])
        source_note = (
            f"; local snapshot registry id={registered_snapshot['snapshot_id']} "
            f"record_hash={registered_snapshot['record_hash']} (local observation only)"
        )
    else:
        # Retained for schema compatibility only; filesystem mtime is not provenance.
        retrieved = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
        source_note = "; filesystem mtime only, not verified retrieval provenance"
    gaps = sum(
        1 for left, right in zip(timestamps, timestamps[1:])
        if (right - left).total_seconds() > 5400
    )
    return {
        "symbol": symbol,
        "asset_class": "GOLD" if symbol.startswith("PAXG") else "CRYPTO",
        "timeframe": "1h",
        "source": f"local archived CSV: {path.name}; upstream provider lineage not independently verified{source_note}",
        "dataset_sha256": digest,
        "row_count": len(timestamps),
        "start_at": timestamps[0].isoformat(),
        "end_at": timestamps[-1].isoformat(),
        "retrieved_at": retrieved.isoformat(),
        "point_in_time_verified": False,
        "point_in_time_method": "Not verified: local registration records only when exact bytes were observed by this project; it does not prove upstream capture time, source vintages, or historical system availability.",
        "revision_policy": "Unknown; source revision and correction history are not present in the archived CSV.",
        "source_verification": "unknown",
        "duplicate_timestamps": 0,
        "out_of_order_transitions": 0,
        "missing_ratio": missing_ratio,
        "gap_count": gaps,
    }


def _descriptive_outcome(timestamps: list[datetime], closes: list[float]) -> tuple[dict[str, Any], list[float]]:
    split = int(len(closes) * 0.70)
    if split < 2 or len(closes) - split < 200:
        raise ValueError("BTC history must contain at least 200 holdout observations after a 70/30 chronological split")
    train_start, train_end = timestamps[0], timestamps[split - 1]
    test_start, test_end = timestamps[split], timestamps[-1]
    holdout = closes[split:]
    returns = [holdout[i] / holdout[i - 1] - 1.0 for i in range(1, len(holdout))]
    mean = sum(returns) / len(returns)
    variance = sum((value - mean) ** 2 for value in returns) / (len(returns) - 1)
    sharpe = mean / math.sqrt(variance) * math.sqrt(24 * 365) if variance > 0 else None
    peak = holdout[0]
    max_drawdown = 0.0
    for value in holdout:
        peak = max(peak, value)
        max_drawdown = max(max_drawdown, (peak - value) / peak * 100.0)
    # Approximate one round trip using the existing research cost convention:
    # 0.10% fee + 0.05% slippage on each side.
    side_cost = 0.0015
    net_factor = (holdout[-1] * (1.0 - side_cost)) / (holdout[0] * (1.0 + side_cost))
    net_return = (net_factor - 1.0) * 100.0
    outcome = {
        "sample_size": len(returns),
        "sample_unit": "observations",
        "out_of_sample_net_return_pct": net_return,
        "benchmark_net_return_pct": 0.0,
        "max_drawdown_pct": max_drawdown,
        "sharpe_ratio": sharpe,
        "confidence_interval_95": None,
        "p_value": None,
        "adjusted_p_value": None,
    }
    design = {
        "hypothesis_id": "descriptive_btc_buy_hold_holdout_v1",
        "hypothesis": "Exploratory descriptive benchmark: BTC buy-and-hold in the final chronological 30% of archived hourly observations versus cash; not a strategy-selection claim.",
        "benchmark": "Cash, 0% return over the same holdout interval",
        "train_start": train_start.isoformat(),
        "train_end": train_end.isoformat(),
        "test_start": test_start.isoformat(),
        "test_end": test_end.isoformat(),
        "walk_forward_windows": 0,
        "holdout_untouched": False,
        "costs_included": True,
        "cost_model": "Approximate one round trip: 0.10% fee plus 0.05% slippage per side; entry and exit cost applied multiplicatively.",
        "candidates_tested": 1,
        "multiple_testing_method": "",
        "preregistered": False,
        "falsification_controls": ["benchmark"],
    }
    return {"design": design, "outcome": outcome}, returns


def build_local_ohlcv_manifest(
    data_dir: str | Path = DEFAULT_DATA_DIR,
    *,
    symbols: Sequence[str] = DEFAULT_SYMBOLS,
    snapshot_registry_path: str | Path | None = None,
) -> dict[str, Any]:
    """Build manifest sections only from explicitly selected local hourly CSV files."""
    root = Path(data_dir).resolve()
    normalized = tuple(str(symbol).strip().upper() for symbol in symbols)
    if len(normalized) < 2 or len(set(normalized)) != len(normalized):
        raise ValueError("at least two unique symbols are required")
    if "BTCUSDT" not in normalized:
        raise ValueError("BTCUSDT must be included because the evidence and uncertainty sections are BTC-specific")
    loaded: dict[str, tuple[list[datetime], list[float], Path, float, bytes]] = {}
    for symbol in normalized:
        path = root / f"{symbol}_1h.csv"
        if not path.is_file():
            raise FileNotFoundError(f"required local OHLCV file is missing: {path.name}")
        timestamps, closes, _, _, missing, file_bytes = _load_ohlcv(path)
        loaded[symbol] = (timestamps, closes, path, missing, file_bytes)

    registry_records = load_snapshot_registry(snapshot_registry_path) if snapshot_registry_path is not None else []
    registered_by_symbol: dict[str, dict[str, Any] | None] = {}
    for symbol, (_, _, path, _, file_bytes) in loaded.items():
        registered_by_symbol[symbol] = find_registered_snapshot(
            registry_records,
            relative_path=path.resolve().relative_to(root).as_posix(),
            symbol=symbol, timeframe="1h",
            sha256=hashlib.sha256(file_bytes).hexdigest(),
            size_bytes=len(file_bytes),
        )

    btc_timestamps, btc_closes, btc_path, btc_missing, btc_bytes = loaded["BTCUSDT"]
    evidence_parts, returns = _descriptive_outcome(btc_timestamps, btc_closes)
    registered_snapshot = registered_by_symbol["BTCUSDT"]
    evidence = {
        "dataset": _lineage(
            btc_path, "BTCUSDT", btc_timestamps, btc_closes, btc_missing, btc_bytes,
            registered_snapshot=registered_snapshot,
        ),
        "design": evidence_parts["design"],
        "outcome": evidence_parts["outcome"],
    }

    conventions = []
    price_history: dict[str, Any] = {}
    for symbol, (timestamps, closes, _, _, file_bytes) in loaded.items():
        conventions.append({
            "symbol": symbol,
            "asset_class": "GOLD" if symbol.startswith("PAXG") else "CRYPTO",
            "quote_currency": "USD",
            "canonical_unit": symbol.removesuffix("USDT"),
            "timeframe": "1h",
            "timezone": "UTC",
            "calendar_id": "24x7",
            "session_type": "continuous",
            "active_weekdays": [0, 1, 2, 3, 4, 5, 6],
            "quoted_quantity": 1.0,
        })
        snapshot = registered_by_symbol[symbol]
        price_history[symbol] = {
            "timestamps": [item.isoformat() for item in timestamps],
            "closes": closes,
            "snapshot_provenance": {
                "status": "REGISTERED_LOCAL_OBSERVATION" if snapshot else "UNREGISTERED_LOCAL_ARCHIVE",
                "snapshot_id": snapshot["snapshot_id"] if snapshot else None,
                "record_hash": snapshot["record_hash"] if snapshot else None,
                "registered_at_utc": snapshot["registered_at_utc"] if snapshot else None,
                "sha256": hashlib.sha256(file_bytes).hexdigest(),
                "size_bytes": len(file_bytes),
                "point_in_time_verified": False,
            },
        }

    return {
        "schema_version": 1,
        "evidence": evidence,
        "comparability": {
            "target_currency": "USD",
            "conventions": conventions,
            "price_history": price_history,
            "minimum_aligned_returns": 200,
        },
        "event_alignment": {"events": [], "cutoffs": []},
        "uncertainty": {
            "returns": returns,
            "bootstrap": {
                "metric": "mean",
                "confidence_level": 0.95,
                "n_resamples": 1000,
                "seed": 1729,
                "method": "moving_block",
                "block_length": 24,
            },
            "sample_unit": "observations",
            "max_lag": 168,
        },
        "advisor_bridge": {
            "claims": [],
            "uncertainty": {
                "series": "BTCUSDT hourly close-to-close asset returns in chronological holdout",
                "interpretation": "Descriptive asset-return diagnostics only; not strategy returns or evidence of predictive edge.",
            },
        },
    }


def write_local_ohlcv_manifest(
    output_path: str | Path = DEFAULT_OUTPUT,
    data_dir: str | Path = DEFAULT_DATA_DIR,
    *,
    symbols: Sequence[str] = DEFAULT_SYMBOLS,
    snapshot_registry_path: str | Path | None = None,
) -> Path:
    target = Path(output_path).resolve()
    if target.suffix.lower() != ".json" or target.name.lower() in {"atlas.db", "market_feed.sqlite"}:
        raise ValueError("manifest output must be a dedicated JSON file")
    manifest = build_local_ohlcv_manifest(
        data_dir, symbols=symbols, snapshot_registry_path=snapshot_registry_path
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    try:
        temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        temporary.replace(target)
    finally:
        if temporary.exists():
            temporary.unlink()
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="Build a transparent Phase H manifest from archived local OHLCV CSVs.")
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--symbols", nargs="+", default=list(DEFAULT_SYMBOLS))
    parser.add_argument("--snapshot-registry", default=None,
                        help="Optional hash-chained local snapshot registry JSONL")
    args = parser.parse_args()
    path = write_local_ohlcv_manifest(
        args.output, args.data_dir, symbols=args.symbols,
        snapshot_registry_path=args.snapshot_registry,
    )
    print(json.dumps({"manifest": str(path), "symbols": [item.upper() for item in args.symbols],
                      "point_in_time_verified": False, "advisory_only": True,
                      "database_access": "none", "execution_authority": "none"}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
