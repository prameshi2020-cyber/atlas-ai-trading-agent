"""Register an existing local OHLCV CSV in the hash-chained research snapshot ledger."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.analysis.snapshot_provenance import DEFAULT_REGISTRY, register_snapshot


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", required=True, help="Existing OHLCV CSV to register")
    parser.add_argument("--root", default=str(ROOT / "data" / "research_ohlcv_ext"))
    parser.add_argument("--registry", default=str(DEFAULT_REGISTRY))
    parser.add_argument("--snapshot-id", required=True)
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--timeframe", default="1h")
    parser.add_argument("--source", required=True, help="Declared source; not independently verified")
    parser.add_argument("--capture-tool", required=True)
    parser.add_argument("--capture-version", required=True)
    args = parser.parse_args()
    record = register_snapshot(
        args.file, root=args.root, snapshot_id=args.snapshot_id,
        symbol=args.symbol.strip().upper(), timeframe=args.timeframe,
        source=args.source, capture_tool=args.capture_tool,
        capture_version=args.capture_version, registry_path=args.registry,
    )
    print(json.dumps({
        "snapshot_id": record["snapshot_id"],
        "relative_path": record["relative_path"],
        "sha256": record["sha256"],
        "record_hash": record["record_hash"],
        "registered_at_utc": record["registered_at_utc"],
        "point_in_time_verified": False,
        "source_verification": "unknown",
        "advisory_only": True,
        "execution_authority": "none",
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
