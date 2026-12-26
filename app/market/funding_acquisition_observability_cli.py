"""Read-only CLI for acquisition recovery observability."""
from __future__ import annotations
import argparse
import json
import sqlite3
from pathlib import Path
from app.market.funding_acquisition_observability import build_acquisition_recovery_report

def _open_read_only(path: str) -> sqlite3.Connection:
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.execute("PRAGMA query_only=ON")
    return conn

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only ATLAS acquisition recovery report")
    parser.add_argument("--checkpoint-db", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--provenance-db")
    parser.add_argument("--expected-interval-seconds", type=int)
    args = parser.parse_args(argv)
    checkpoint = _open_read_only(args.checkpoint_db)
    provenance = _open_read_only(args.provenance_db) if args.provenance_db else None
    try:
        report = build_acquisition_recovery_report(
            checkpoint, args.run_id, provenance_conn=provenance,
            expected_interval_seconds=args.expected_interval_seconds,
        )
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
        return 2 if report["health"] == "FAIL" else 0
    finally:
        checkpoint.close()
        if provenance is not None:
            provenance.close()

if __name__ == "__main__":
    raise SystemExit(main())
