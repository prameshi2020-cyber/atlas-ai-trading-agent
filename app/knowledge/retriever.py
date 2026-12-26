from __future__ import annotations

import json
import re
from typing import Any

from app.knowledge.validation import (
    ENTRIES_PATH,
    SOURCES_PATH,
    validate_knowledge_registry,
)

_TOKEN = re.compile(r"[a-z0-9]+", re.IGNORECASE)
_STOPWORDS = frozenset({
    "a", "an", "the", "to", "of", "in", "on", "for", "and", "or",
    "by", "with", "is", "are", "was", "were", "be", "been", "being",
    "how", "what", "which", "where", "when", "why", "who", "whom",
    "can", "could", "would", "should", "do", "does", "did", "from",
    "at", "as", "that", "this", "these", "those", "it", "its", "into",
    "about", "over", "under", "using", "use", "me", "my", "your",
})


def load_knowledge() -> dict[str, Any]:
    """Load the curated corpus only after validating its cross-file source contract."""
    try:
        payload = json.loads(ENTRIES_PATH.read_text(encoding="utf-8"))
        sources = json.loads(SOURCES_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"knowledge registry cannot be loaded: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(sources, dict):
        raise ValueError("knowledge registries must have object roots")
    report = validate_knowledge_registry(payload, sources)
    if not report.valid:
        raise ValueError("knowledge registry validation failed: " + "; ".join(report.issues))
    return payload


def load_sources() -> dict[str, Any]:
    """Load the validated source registry."""
    load_knowledge()
    payload = json.loads(SOURCES_PATH.read_text(encoding="utf-8"))
    return payload


def _tokens(value: Any) -> set[str]:
    return {
        token for token in _TOKEN.findall(str(value or "").lower())
        if token not in _STOPWORDS
    }


def search_knowledge(
    query: str, *, limit: int = 8, min_matched_terms: int = 1
) -> list[dict[str, Any]]:
    if not isinstance(query, str) or not query.strip():
        return []
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")
    if (
        isinstance(min_matched_terms, bool)
        or not isinstance(min_matched_terms, int)
        or min_matched_terms < 1
    ):
        raise ValueError("min_matched_terms must be a positive integer")

    normalized_query = " ".join(query.lower().split())
    terms = _tokens(normalized_query)
    if not terms:
        return []

    ranked: list[tuple[int, str, dict[str, Any]]] = []
    for entry in load_knowledge()["entries"]:
        fields = {
            "title": _tokens(entry.get("title")),
            "domain": _tokens(entry.get("domain")),
            "tags": _tokens(" ".join(entry.get("tags", []))),
            "summary": _tokens(entry.get("summary")),
            "application": _tokens(entry.get("application")),
            "limitations": _tokens(entry.get("limitations")),
            "id": _tokens(entry.get("id")),
        }
        score = (
            4 * len(terms & fields["title"])
            + 3 * len(terms & fields["tags"])
            + 2 * len(terms & fields["domain"])
            + 2 * len(terms & fields["id"])
            + len(terms & fields["summary"])
            + len(terms & fields["application"])
            + len(terms & fields["limitations"])
        )
        title = str(entry.get("title", "")).lower()
        if normalized_query in title:
            score += 5
        matched_terms = terms & set().union(*fields.values())
        if score and len(matched_terms) >= min_matched_terms:
            result = dict(entry)
            result["relevance"] = score
            result["matched_terms"] = sorted(matched_terms)
            ranked.append((score, str(entry.get("id", "")), result))

    ranked.sort(key=lambda item: (-item[0], item[1]))
    return [dict(item[2]) for item in ranked[: min(limit, 20)]]


def render_research_context(
    query: str, *, limit: int = 5, max_chars: int = 6000,
    min_matched_terms: int = 2,
) -> str:
    """Render bounded, source-resolved advisory context for the separate LLM advisor."""
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 500:
        raise ValueError("max_chars must be an integer >= 500")
    if (
        isinstance(min_matched_terms, bool)
        or not isinstance(min_matched_terms, int)
        or min_matched_terms < 1
    ):
        raise ValueError("min_matched_terms must be a positive integer")
    matches = search_knowledge(
        query, limit=limit, min_matched_terms=min_matched_terms
    )
    if not matches:
        return "No matching curated knowledge. Do not infer missing evidence."

    sources = {
        source["id"]: source
        for source in load_sources()["sources"]
    }
    lines = [
        "CURATED ATLAS RESEARCH CONTEXT (advisory only; not a trade instruction):",
        "Retrieved entries are curated reference material, not proof that a strategy works.",
    ]
    for entry in matches:
        source_lines = []
        for source_id in entry["sources"]:
            source = sources[source_id]
            source_lines.append(
                f"- [{source_id}] {source['title']} — {source['publisher']} "
                f"({source['type']}): {source['url']}"
            )
        section = [
            f"\n## {entry['title']} [{entry['id']}]",
            f"Evidence class: {entry['evidence_level']}",
            f"Relevance score: {entry['relevance']}; matched terms: {', '.join(entry['matched_terms'])}",
            str(entry["summary"]),
            f"Application: {entry['application']}",
            f"Limitations: {entry['limitations']}",
            "Sources:",
            *source_lines,
        ]
        candidate = "\n".join(lines + section)
        if len(candidate) > max_chars:
            if len(lines) == 2:
                return candidate[:max_chars]
            break
        lines.extend(section)
    rendered = "\n".join(lines)
    return rendered[:max_chars]
