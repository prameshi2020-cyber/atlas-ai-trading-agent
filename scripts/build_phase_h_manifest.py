"""Generate an honest Phase H manifest from archived local hourly CSVs."""
from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.analysis.phase_h_manifest_builder import main

if __name__ == "__main__":
    raise SystemExit(main())
