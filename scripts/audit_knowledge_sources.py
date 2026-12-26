from __future__ import annotations

import argparse
from collections import Counter
from datetime import date
import json
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
SOURCES_PATH = ROOT / "knowledge" / "sources.json"
PUBLISHER_IDENTITY_PATH = ROOT / "knowledge" / "publisher_identity_registry.json"


def _concentration_metrics(counts: Counter, total: int) -> dict:
    """Return descriptive concentration metrics, not independence proof."""
    if total <= 0:
        return {
            "category_count": 0,
            "hhi": 0.0,
            "top_3_share": 0.0,
            "largest_share": 0.0,
        }
    shares = [count / total for count in counts.values()]
    return {
        "category_count": len(counts),
        "hhi": round(sum(share * share for share in shares), 6),
        "top_3_share": round(sum(sorted(shares, reverse=True)[:3]), 6),
        "largest_share": round(max(shares, default=0.0), 6),
    }


def _load_publisher_identity_registry(publisher_labels: set[str]) -> tuple[dict, list]:
    """Load explicit, evidence-backed publisher-family mappings.

    Unmapped labels remain distinct. A grouping is an organization-family
    diagnostic only; it is not evidence that sources are editorially
    independent or substantively support the same claims.
    """
    payload = json.loads(PUBLISHER_IDENTITY_PATH.read_text(encoding="utf-8"))
    if payload.get("schema_version") != 1:
        raise ValueError("publisher identity registry schema_version must be 1")

    entities = payload.get("entities")
    if not isinstance(entities, list):
        raise ValueError("publisher identity registry entities must be a list")

    alias_to_entity = {}
    seen_ids = set()
    seen_names = set()
    normalized_aliases = set()

    for entity in entities:
        if not isinstance(entity, dict):
            raise ValueError("publisher identity entities must be objects")
        entity_id = entity.get("id")
        canonical_name = entity.get("canonical_name")
        labels = entity.get("publisher_labels")
        evidence = entity.get("evidence")

        if not isinstance(entity_id, str) or not entity_id.strip():
            raise ValueError("publisher identity id must be a non-empty string")
        if entity_id in seen_ids:
            raise ValueError(f"duplicate publisher identity id: {entity_id}")
        seen_ids.add(entity_id)

        if not isinstance(canonical_name, str) or not canonical_name.strip():
            raise ValueError(f"canonical_name must be non-empty for {entity_id}")
        if canonical_name.casefold() in seen_names:
            raise ValueError(f"duplicate canonical publisher name: {canonical_name}")
        seen_names.add(canonical_name.casefold())

        if not isinstance(labels, list) or not labels:
            raise ValueError(f"publisher_labels must be a non-empty list for {entity_id}")
        if not isinstance(evidence, list) or not evidence:
            raise ValueError(f"evidence must be a non-empty list for {entity_id}")
        if not isinstance(entity.get("rationale"), str) or not entity["rationale"].strip():
            raise ValueError(f"rationale must be non-empty for {entity_id}")
        if not isinstance(entity.get("grouping_scope"), str) or not entity["grouping_scope"].strip():
            raise ValueError(f"grouping_scope must be non-empty for {entity_id}")

        for item in evidence:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("url"), str)
                or urlparse(item["url"]).scheme != "https"
                or not isinstance(item.get("supports"), str)
                or not item["supports"].strip()
            ):
                raise ValueError(f"invalid evidence record for publisher identity {entity_id}")

        for label in labels:
            if not isinstance(label, str) or not label.strip():
                raise ValueError(f"publisher labels must be non-empty strings for {entity_id}")
            normalized = label.casefold()
            if normalized in normalized_aliases:
                raise ValueError(f"publisher label mapped more than once: {label}")
            normalized_aliases.add(normalized)
            if label not in publisher_labels:
                raise ValueError(
                    f"publisher identity alias is not present in sources.json: {label}"
                )
            alias_to_entity[label] = entity

    return alias_to_entity, entities


def audit_sources(*, as_of: date | None = None, stale_after_days: int = 180) -> dict:
    if isinstance(stale_after_days, bool) or not isinstance(stale_after_days, int) or stale_after_days < 1:
        raise ValueError("stale_after_days must be a positive integer")
    as_of = as_of or date.today()
    payload = json.loads(SOURCES_PATH.read_text(encoding="utf-8"))
    rows = payload["sources"]
    result = []
    publishers = Counter()
    domains = Counter()
    publisher_identity_ids = Counter()
    publisher_identity_names = Counter()
    counts = Counter()

    source_publisher_labels = {source["publisher"] for source in rows}
    alias_to_entity, identity_entities = _load_publisher_identity_registry(
        source_publisher_labels
    )

    for source in rows:
        publisher = source["publisher"]
        domain = urlparse(source["url"]).netloc.lower()
        publishers[publisher] += 1
        domains[domain] += 1

        identity = alias_to_entity.get(publisher)
        if identity is None:
            identity_id = f"unmapped:{publisher}"
            identity_name = publisher
            identity_status = "unmapped"
        else:
            identity_id = identity["id"]
            identity_name = identity["canonical_name"]
            identity_status = "mapped"

        publisher_identity_ids[identity_id] += 1
        publisher_identity_names[identity_name] += 1

        raw_date = source.get("last_verified_at")
        try:
            verified = date.fromisoformat(raw_date) if raw_date else None
        except (TypeError, ValueError):
            verified = None
        age = (as_of - verified).days if verified else None
        if age is not None and age < 0:
            status = "invalid_future_date"
        elif verified is None:
            status = "unknown"
        elif age > stale_after_days:
            status = "stale"
        elif source.get("verification_status") != "reachable":
            status = "needs_review"
        else:
            status = "current"
        counts[status] += 1
        result.append({
            "id": source["id"],
            "title": source["title"],
            "publisher": publisher,
            "publisher_identity": identity_name,
            "publisher_identity_status": identity_status,
            "domain": domain,
            "last_verified_at": raw_date,
            "age_days": age,
            "status": status,
            "verification_scope": source.get("verification_scope"),
        })

    total = len(rows)
    publisher_metrics = _concentration_metrics(publishers, total)
    domain_metrics = _concentration_metrics(domains, total)
    identity_metrics = _concentration_metrics(publisher_identity_ids, total)
    mapped_labels = set(alias_to_entity)
    unmapped_labels = source_publisher_labels - mapped_labels
    identity_mappings = []
    for entity in identity_entities:
        identity_mappings.append({
            "id": entity["id"],
            "canonical_name": entity["canonical_name"],
            "publisher_labels": entity["publisher_labels"],
            "source_count": sum(publishers[label] for label in entity["publisher_labels"]),
            "grouping_scope": entity["grouping_scope"],
            "rationale": entity["rationale"],
            "evidence": entity["evidence"],
        })

    return {
        "schema_version": 1,
        "as_of": as_of.isoformat(),
        "stale_after_days": stale_after_days,
        "source_count": total,
        "status_counts": {key: counts.get(key, 0) for key in ("current", "unknown", "stale", "needs_review", "invalid_future_date")},
        "publisher_counts": dict(sorted(publishers.items(), key=lambda item: (-item[1], item[0]))),
        "publisher_identity_counts": dict(sorted(publisher_identity_names.items(), key=lambda item: (-item[1], item[0]))),
        "domain_counts": dict(sorted(domains.items(), key=lambda item: (-item[1], item[0]))),
        "publisher_identity_mappings": identity_mappings,
        "diversity_metrics": {
            "publisher": publisher_metrics,
            "publisher_identity": {
                **identity_metrics,
                "mapped_source_count": sum(publisher_identity_ids[entity["id"]] for entity in identity_entities),
                "unmapped_source_count": sum(publisher_identity_ids[f"unmapped:{label}"] for label in unmapped_labels),
                "mapped_publisher_label_count": len(mapped_labels),
                "unmapped_publisher_label_count": len(unmapped_labels),
            },
            "domain": domain_metrics,
            "interpretation": (
                "Publisher-label and domain metrics are descriptive. Publisher identity groups "
                "are explicit organization-family mappings supported by recorded evidence; "
                "publisher labels and domains are not verified independent evidence origins, "
                "and the groups do not establish editorial independence, source independence, "
                "or claim support."
            ),
        },
        "sources": sorted(result, key=lambda item: (item["status"], item["publisher"], item["id"])),
        "limitations": [
            "Direct page-open verification confirms reachability and page identity only.",
            "It does not certify that a source substantively supports every claim in an entry.",
            "Publisher or domain concentration is descriptive and does not establish source independence.",
            "Publisher identity groups are organization-family rollups and do not imply identical editorial control.",
            "Unknown means no verification date is recorded; it does not prove that the URL is unavailable.",
        ],
        "advisory_only": True,
        "execution_authority": "none",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline ATLAS source verification and freshness audit")
    parser.add_argument("--as-of", help="ISO date for deterministic audit, defaults to today")
    parser.add_argument("--stale-after-days", type=int, default=180)
    args = parser.parse_args(argv)
    try:
        as_of = date.fromisoformat(args.as_of) if args.as_of else date.today()
        report = audit_sources(as_of=as_of, stale_after_days=args.stale_after_days)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({"valid": False, "error": str(exc), "advisory_only": True, "execution_authority": "none"}, indent=2))
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
