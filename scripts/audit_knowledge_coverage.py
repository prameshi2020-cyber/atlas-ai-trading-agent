from __future__ import annotations

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.knowledge.retriever import load_knowledge  # noqa: E402


def audit_coverage() -> dict:
    matrix_path = ROOT / "knowledge" / "coverage_targets.json"
    matrix = json.loads(matrix_path.read_text(encoding="utf-8"))
    entries = load_knowledge()["entries"]
    results = []
    for target in matrix["targets"]:
        domains = set(target.get("domains", []))
        tags = {str(tag).lower() for tag in target.get("tags", [])}
        matches = []
        for entry in entries:
            entry_domain = str(entry.get("domain", "")).lower()
            entry_tags = {str(tag).lower() for tag in entry.get("tags", [])}
            if entry_domain in domains or tags.intersection(entry_tags):
                matches.append(entry["id"])
        minimum = int(target["minimum_entries"])
        status = "gap" if not matches else (
            "covered" if len(matches) >= minimum else "partial"
        )
        results.append({
            "id": target["id"],
            "label": target["label"],
            "priority": target["priority"],
            "status": status,
            "matched_entry_count": len(matches),
            "minimum_entries": minimum,
            "matched_entry_ids": sorted(matches),
        })
    counts = {
        status: sum(item["status"] == status for item in results)
        for status in ("covered", "partial", "gap")
    }
    return {
        "schema_version": 1,
        "read_only": True,
        "entry_count": len(entries),
        "target_count": len(results),
        "status_counts": counts,
        "targets": results,
        "limitations": [
            "Entry counts measure topic presence, not evidence strength or correctness.",
            "This audit does not check URL availability, publication freshness, or source independence.",
            "This audit does not certify a target as substantively covered; expert review and claim-level source verification remain required.",
        ],
    }


if __name__ == "__main__":
    print(json.dumps(audit_coverage(), ensure_ascii=False, indent=2, sort_keys=True))
