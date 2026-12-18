from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.analysis.core3_correlation_radar import (  # noqa: E402
    DEFAULT_BASKET,
    DEFAULT_WINDOWS_DAYS,
    RadarInputError,
    build_core3_radar_report,
    load_trigger_hints_from_advisory_json,
    write_radar_artifacts,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Offline advisory-only Core-3 Correlation & Trigger Radar generator."
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=REPO_ROOT / "data" / "research_daily",
        help="Directory containing <SYMBOL>_1d.csv files.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=REPO_ROOT / "reports" / "core3_correlation_radar",
        help="Directory for latest.json and latest.md artifacts.",
    )
    parser.add_argument(
        "--advisory-json",
        type=Path,
        default=REPO_ROOT / "reports" / "daily_trend_advisory" / "latest_core3.json",
        help="Optional latest_core3.json for state and trigger distance hints.",
    )
    parser.add_argument(
        "--windows",
        type=int,
        nargs="+",
        default=list(DEFAULT_WINDOWS_DAYS),
        help="Rolling correlation windows in days (e.g., 20 60).",
    )
    parser.add_argument(
        "--basket",
        type=str,
        nargs=3,
        default=list(DEFAULT_BASKET),
        help="Three basket symbols (default: BTCUSDT ETHUSDT PAXGUSDT).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        hints = load_trigger_hints_from_advisory_json(args.advisory_json)
        report = build_core3_radar_report(
            data_dir=args.data_dir,
            basket=args.basket,
            windows_days=args.windows,
            trigger_hints=hints,
        )
        json_path, md_path = write_radar_artifacts(report, args.output_dir)
    except (RadarInputError, OSError, ValueError) as exc:
        print(f"[FAILED_CLOSED] {exc}", file=sys.stderr)
        return 2

    print(
        f"status={report['status']} as_of_date={report['as_of_date']} "
        f"json={json_path} md={md_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())