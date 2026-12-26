"""Run a read-only Phase F provenance integrity audit on a migrated SQLite DB.

Example:
    python -m app.market.funding_provenance_audit_cli --db E:\\ATLAS\\data\\...
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from app.market.funding_provenance_audit import audit_funding_provenance_v1


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only Phase F provenance audit")
    parser.add_argument("--db", required=True, help="Path to a migrated Phase F SQLite database")
    args = parser.parse_args()
    path = Path(args.db).expanduser().resolve()
    if not path.is_file():
        parser.error(f"database file does not exist: {path}")
    uri = path.as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        report = audit_funding_provenance_v1(conn)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["status"] == "PASS" else 2
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
