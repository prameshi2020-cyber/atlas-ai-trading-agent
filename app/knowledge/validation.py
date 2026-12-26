from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import hashlib
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
ENTRIES_PATH = ROOT / "knowledge" / "entries.json"
SOURCES_PATH = ROOT / "knowledge" / "sources.json"
_ID = re.compile(r"^[a-z][a-z0-9_]{1,79}$")


@dataclass(frozen=True, slots=True)
class KnowledgeValidationReport:
    valid: bool
    entry_count: int
    source_count: int
    unresolved_source_ids: tuple[str, ...]
    unreferenced_source_ids: tuple[str, ...]
    issues: tuple[str, ...]
    registry_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "entry_count": self.entry_count,
            "source_count": self.source_count,
            "unresolved_source_ids": list(self.unresolved_source_ids),
            "unreferenced_source_ids": list(self.unreferenced_source_ids),
            "issues": list(self.issues),
            "registry_sha256": self.registry_sha256,
            "advisory_only": True,
            "execution_authority": "none",
        }


def _load_json(path: Path, label: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"{label} registry cannot be read: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} registry contains invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"{label} registry root must be an object")
    return payload


def validate_knowledge_registry(
    entries_payload: dict[str, Any] | None = None,
    sources_payload: dict[str, Any] | None = None,
) -> KnowledgeValidationReport:
    """Validate cross-file references and schema without network or database access."""
    entries_data = entries_payload if entries_payload is not None else _load_json(ENTRIES_PATH, "entries")
    sources_data = sources_payload if sources_payload is not None else _load_json(SOURCES_PATH, "sources")
    if not isinstance(entries_data, dict) or not isinstance(sources_data, dict):
        raise TypeError("registry payloads must be dictionaries")

    issues: list[str] = []
    entries = entries_data.get("entries")
    sources = sources_data.get("sources")
    if not isinstance(entries, list):
        entries = []
        issues.append("entries registry must contain an 'entries' list")
    if not isinstance(sources, list):
        sources = []
        issues.append("sources registry must contain a 'sources' list")

    entry_ids: list[str] = []
    source_ids: list[str] = []
    references: list[str] = []

    for index, entry in enumerate(entries):
        prefix = f"entry[{index}]"
        if not isinstance(entry, dict):
            issues.append(f"{prefix} must be an object")
            continue
        entry_id = entry.get("id")
        if not isinstance(entry_id, str) or not _ID.fullmatch(entry_id):
            issues.append(f"{prefix} has an invalid id")
        else:
            entry_ids.append(entry_id)
        for field in ("title", "domain", "evidence_level", "summary", "application", "limitations"):
            value = entry.get(field)
            if not isinstance(value, str) or not value.strip():
                issues.append(f"{prefix}.{field} must be non-empty text")
        tags = entry.get("tags")
        if not isinstance(tags, list) or not tags or any(not isinstance(tag, str) or not tag.strip() for tag in tags):
            issues.append(f"{prefix}.tags must be a non-empty list of non-empty strings")
        refs = entry.get("sources")
        if not isinstance(refs, list) or not refs or any(not isinstance(ref, str) or not ref.strip() for ref in refs):
            issues.append(f"{prefix}.sources must be a non-empty list of source IDs")
        else:
            references.extend(refs)

    for index, source in enumerate(sources):
        prefix = f"source[{index}]"
        if not isinstance(source, dict):
            issues.append(f"{prefix} must be an object")
            continue
        source_id = source.get("id")
        if not isinstance(source_id, str) or not _ID.fullmatch(source_id):
            issues.append(f"{prefix} has an invalid id")
        else:
            source_ids.append(source_id)
        for field in ("title", "publisher", "type", "url"):
            value = source.get(field)
            if not isinstance(value, str) or not value.strip():
                issues.append(f"{prefix}.{field} must be non-empty text")
        url = source.get("url")
        if isinstance(url, str) and url.strip():
            parsed = urlparse(url.strip())
            if parsed.scheme != "https" or not parsed.netloc:
                issues.append(f"{prefix}.url must be an absolute HTTPS URL")

        provenance_fields = (
            "last_verified_at", "verification_status",
            "verification_method", "verification_scope",
        )
        provenance_values = [source.get(field) for field in provenance_fields]
        provenance_present = [value is not None for value in provenance_values]
        if any(provenance_present) and not all(provenance_present):
            issues.append(
                f"{prefix} verification provenance must be complete or entirely unknown"
            )
        elif all(provenance_present):
            verified_at = source.get("last_verified_at")
            try:
                if not isinstance(verified_at, str):
                    raise TypeError("date must be text")
                date.fromisoformat(verified_at)
            except (TypeError, ValueError):
                issues.append(f"{prefix}.last_verified_at must be an ISO date")
            for field in provenance_fields[1:]:
                value = source.get(field)
                if not isinstance(value, str) or not value.strip():
                    issues.append(f"{prefix}.{field} must be non-empty text when provenance is present")

    duplicates_entries = sorted({item for item in entry_ids if entry_ids.count(item) > 1})
    duplicates_sources = sorted({item for item in source_ids if source_ids.count(item) > 1})
    if duplicates_entries:
        issues.append("duplicate entry IDs: " + ", ".join(duplicates_entries))
    if duplicates_sources:
        issues.append("duplicate source IDs: " + ", ".join(duplicates_sources))

    unresolved = tuple(sorted(set(references) - set(source_ids)))
    unreferenced = tuple(sorted(set(source_ids) - set(references)))
    if unresolved:
        issues.append("unresolved source references: " + ", ".join(unresolved))
    if unreferenced:
        issues.append("unreferenced sources: " + ", ".join(unreferenced))

    for label, payload in (("entries", entries_data), ("sources", sources_data)):
        if "version" in payload and (isinstance(payload["version"], bool) or not isinstance(payload["version"], int) or payload["version"] < 1):
            issues.append(f"{label}.version must be a positive integer")
        if "updated_at" in payload:
            try:
                date.fromisoformat(payload["updated_at"])
            except (TypeError, ValueError):
                issues.append(f"{label}.updated_at must be an ISO date")

    canonical = json.dumps(
        {"entries": entries_data, "sources": sources_data},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    return KnowledgeValidationReport(
        valid=not issues,
        entry_count=len(entries),
        source_count=len(sources),
        unresolved_source_ids=unresolved,
        unreferenced_source_ids=unreferenced,
        issues=tuple(issues),
        registry_sha256=digest,
    )


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Read-only ATLAS knowledge registry validator")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args(argv)
    try:
        report = validate_knowledge_registry()
    except (OSError, ValueError, TypeError) as exc:
        payload = {"valid": False, "issues": [str(exc)], "advisory_only": True, "execution_authority": "none"}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 2
    payload = report.to_dict()
    print(json.dumps(payload, ensure_ascii=False, indent=2) if args.json else json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if report.valid else 2


if __name__ == "__main__":
    raise SystemExit(main())
