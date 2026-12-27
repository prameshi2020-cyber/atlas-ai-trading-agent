"""CLI entry point for the offline Phase H integration runner."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.analysis.phase_h_integration import (
    DEFAULT_PHASE_H_INPUT_PATH, DEFAULT_PHASE_H_OUTPUT_PATH,
    run_phase_h_integration,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build an offline, advisory-only Phase H report.")
    parser.add_argument("--input", default=str(DEFAULT_PHASE_H_INPUT_PATH), help="Explicit Phase H input manifest (JSON).")
    parser.add_argument("--output", default=str(DEFAULT_PHASE_H_OUTPUT_PATH), help="Dedicated JSON report output path.")
    parser.add_argument("--knowledge-dir", default=None, help="Optional directory containing the three claim-support registry JSON files.")
    args = parser.parse_args()
    report = run_phase_h_integration(args.input, args.output, knowledge_dir=args.knowledge_dir)
    print(json.dumps({
        "status": report["status"],
        "generated_at": report["generated_at"],
        "output": args.output,
        "component_statuses": report["component_statuses"],
        "deployment_ready": report["deployment_ready"],
        "execution_authority": report["execution_authority"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
