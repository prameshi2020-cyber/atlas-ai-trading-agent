from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.knowledge.validation import validate_knowledge_registry


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate ATLAS curated knowledge and source references")
    parser.add_argument("--json", action="store_true", help="emit JSON report")
    args = parser.parse_args()
    report = validate_knowledge_registry()
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    return 0 if report.valid else 2


if __name__ == "__main__":
    raise SystemExit(main())
