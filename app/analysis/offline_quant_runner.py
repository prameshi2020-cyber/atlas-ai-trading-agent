"""
Offline CSV/JSON-to-Quant-Lab runner and CLI for ATLAS.

Architecture guarantees:
- Strictly offline and read-only on trading/risk subsystems: NEVER imports
  ``app.trading``, ``app.risk``, ``app.strategy``, or network clients, and
  NEVER reads from or writes to ``data/atlas.db``.
- Fail-closed & deterministic: refuses invalid file extensions, database
  paths, naive timestamps, failed data-quality gates, or incomplete
  walk-forward tournaments before emitting reports or persisting runs.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any

from app.analysis.experiment_store import ResearchExperimentStore
from app.analysis.history_loader import (
    FORBIDDEN_DB_SUFFIXES,
    load_multi_asset_bundle_from_files,
)
from app.analysis.multi_asset_history import (
    VALID_ASSET_CLASSES,
    AssetInstrumentSpec,
    MultiAssetHistoryBundle,
)
from app.analysis.quant_report import (
    QuantLabReport,
    build_quant_lab_report,
    write_html_report,
)
from app.analysis.regime import RegimeConfig
from app.analysis.research_gate import DataQualityConfig
from app.analysis.walk_forward import WalkForwardConfig


def _ensure_safe_output_path(path: str | Path, *, label: str) -> Path:
    raw = str(path).strip()
    if not raw:
        raise ValueError(f"{label} cannot be empty")
    resolved = Path(raw)
    if resolved.suffix.lower() in FORBIDDEN_DB_SUFFIXES or resolved.name.lower() == "atlas.db":
        raise ValueError(f"refusing to write {label} into database path: {resolved}")
    return resolved


@dataclass(frozen=True, slots=True)
class OfflineQuantRunResult:
    """Complete deterministic output of an offline CSV/JSON quant lab run."""

    bundle: MultiAssetHistoryBundle
    report: QuantLabReport
    experiment_run_id: str | None = None
    html_report_path: Path | None = None
    json_report_path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument": {
                "symbol": self.bundle.spec.symbol,
                "asset_class": self.bundle.spec.asset_class,
                "provider": self.bundle.spec.provider,
                "native_timeframe": self.bundle.spec.native_timeframe,
                "active_timeframe": self.bundle.timeframe,
                "chunk_count": self.bundle.chunk_count,
                "dropped_duplicate_rows": self.bundle.dropped_duplicate_rows,
                "row_count": self.bundle.row_count,
            },
            "experiment_run_id": self.experiment_run_id,
            "html_report_path": str(self.html_report_path) if self.html_report_path is not None else None,
            "json_report_path": str(self.json_report_path) if self.json_report_path is not None else None,
            "quant_report": self.report.to_dict(),
        }


def run_offline_quant_from_files(
    *,
    spec: AssetInstrumentSpec,
    file_paths: Sequence[str | Path],
    resample_to: str | None = None,
    sort_timestamps: bool = False,
    quality_config: DataQualityConfig | None = None,
    regime_config: RegimeConfig | None = None,
    walk_forward_config: WalkForwardConfig | None = None,
    mc_simulations: int = 250,
    mc_seed: int = 42,
    evaluation_time: datetime | None = None,
    store_db_path: str | Path | None = None,
    html_output_path: str | Path | None = None,
    json_output_path: str | Path | None = None,
) -> OfflineQuantRunResult:
    """
    Load local CSV/JSON history chunks, validate & optionally resample them,
    execute the 6-strategy quant tournament + Monte Carlo audit, and optionally
    persist results to an isolated experiment SQLite DB and HTML/JSON files.
    """
    if not isinstance(spec, AssetInstrumentSpec):
        raise TypeError("spec must be an AssetInstrumentSpec")

    eval_ts = evaluation_time or datetime.now(timezone.utc)
    if not isinstance(eval_ts, datetime) or eval_ts.utcoffset() is None:
        raise ValueError("evaluation_time must be a timezone-aware datetime")

    safe_html_path = (
        _ensure_safe_output_path(html_output_path, label="html_output_path")
        if html_output_path is not None
        else None
    )
    safe_json_path = (
        _ensure_safe_output_path(json_output_path, label="json_output_path")
        if json_output_path is not None
        else None
    )

    store: ResearchExperimentStore | None = None
    if store_db_path is not None:
        store = ResearchExperimentStore(store_db_path)

    bundle = load_multi_asset_bundle_from_files(
        spec=spec,
        file_paths=file_paths,
        resample_to=resample_to,
        sort_timestamps=sort_timestamps,
        quality_config=quality_config,
        regime_config=regime_config,
        compute_regime=True,
    )

    if not bundle.quality.passed:
        issues = ", ".join(bundle.quality.issues) or "unknown data quality failure"
        raise ValueError(
            f"data quality check failed for {spec.symbol} ({bundle.timeframe}): {issues}"
        )

    report = build_quant_lab_report(
        symbol=spec.symbol,
        timeframe=bundle.timeframe,
        raw_frame=bundle.frame,
        walk_forward_config=walk_forward_config,
        mc_simulations=mc_simulations,
        mc_seed=mc_seed,
        evaluation_time=eval_ts,
    )

    if not report.tournament.data_quality.passed or report.tournament.batch_result is None:
        issues = ", ".join(report.tournament.data_quality.issues) or "tournament failed closed"
        raise ValueError(
            f"quant tournament failed closed for {spec.symbol} ({bundle.timeframe}): {issues}"
        )

    run_id: str | None = None
    if store is not None:
        run_id = store.record_outcome(report.tournament)

    saved_html: Path | None = None
    if safe_html_path is not None:
        saved_html = write_html_report(report, safe_html_path)

    result = OfflineQuantRunResult(
        bundle=bundle,
        report=report,
        experiment_run_id=run_id,
        html_report_path=saved_html,
        json_report_path=safe_json_path,
    )

    if safe_json_path is not None:
        safe_json_path.parent.mkdir(parents=True, exist_ok=True)
        safe_json_path.write_text(
            json.dumps(result.to_dict(), indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )

    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="ATLAS offline CSV/JSON quant tournament, Monte Carlo audit & HTML dashboard runner."
    )
    parser.add_argument("--symbol", required=True, help="Instrument symbol, e.g. BTCUSDT or XAUUSD.")
    parser.add_argument(
        "--asset-class",
        required=True,
        choices=VALID_ASSET_CLASSES,
        help="Asset class (CRYPTO, FX, GOLD, STOCKS).",
    )
    parser.add_argument("--timeframe", default="1m", help="Native timeframe of input files (default: 1m).")
    parser.add_argument(
        "--files",
        required=True,
        help="Comma-separated paths to ordered local .csv or .json OHLCV files.",
    )
    parser.add_argument("--resample-to", default=None, help="Optional target timeframe (e.g. 5m, 15m, 1h).")
    parser.add_argument("--sort-timestamps", action="store_true", help="Sort rows ascending before stitching.")
    parser.add_argument("--mc-simulations", type=int, default=250, help="Monte Carlo bootstrap count (default: 250).")
    parser.add_argument("--mc-seed", type=int, default=42, help="Deterministic RNG seed (default: 42).")
    parser.add_argument(
        "--store-db",
        default=None,
        help="Optional isolated research SQLite DB path (e.g. data/research_experiments.db; refuses atlas.db).",
    )
    parser.add_argument("--html-out", default=None, help="Optional output path for HTML dashboard.")
    parser.add_argument("--json-out", default=None, help="Optional output path for JSON summary report.")

    args = parser.parse_args(list(argv) if argv is not None else None)
    raw_files = [item.strip() for item in args.files.split(",") if item.strip()]
    if not raw_files:
        raise ValueError("--files must specify at least one .csv or .json path")

    spec = AssetInstrumentSpec(
        symbol=args.symbol,
        asset_class=args.asset_class,
        native_timeframe=args.timeframe,
        provider="local_file",
    )

    result = run_offline_quant_from_files(
        spec=spec,
        file_paths=raw_files,
        resample_to=args.resample_to,
        sort_timestamps=args.sort_timestamps,
        mc_simulations=args.mc_simulations,
        mc_seed=args.mc_seed,
        store_db_path=args.store_db,
        html_output_path=args.html_out,
        json_output_path=args.json_out,
    )

    selected_candidate = (
        result.report.tournament.batch_result.selected_candidate_id
        if result.report.tournament.batch_result is not None
        else None
    )
    print(
        json.dumps(
            {
                "symbol": result.bundle.spec.symbol,
                "asset_class": result.bundle.spec.asset_class,
                "timeframe": result.bundle.timeframe,
                "rows": result.bundle.row_count,
                "selected_candidate_id": selected_candidate,
                "experiment_run_id": result.experiment_run_id,
                "html_report_path": str(result.html_report_path) if result.html_report_path else None,
                "json_report_path": str(result.json_report_path) if result.json_report_path else None,
            },
            indent=2,
            allow_nan=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))