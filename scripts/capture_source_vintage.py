"""Capture an immutable local source response and register its observed vintage."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.analysis.source_vintage import (
    DEFAULT_ARTIFACT_ROOT, DEFAULT_REGISTRY, capture_source_vintage,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", required=True, help="Exact raw response/artifact bytes to capture")
    parser.add_argument("--logical-record-id", required=True, help="Stable ID shared by revisions")
    parser.add_argument("--provider", required=True, help="Declared provider; not independently authenticated")
    parser.add_argument("--source-endpoint", required=True)
    parser.add_argument("--instrument", required=True)
    parser.add_argument("--timeframe", required=True)
    parser.add_argument("--retrieval-tool", required=True)
    parser.add_argument("--retrieval-version", required=True)
    parser.add_argument("--request-fingerprint", required=True, help="Stable hash/label of request parameters")
    parser.add_argument("--source-version-id", default=None)
    parser.add_argument("--published-at-utc", default=None, help="Optional provider-declared timestamp; unverified")
    parser.add_argument("--revision-of", default=None, help="Latest version_id for a correction/revision")
    parser.add_argument("--artifact-root", default=str(DEFAULT_ARTIFACT_ROOT))
    parser.add_argument("--registry", default=str(DEFAULT_REGISTRY))
    args = parser.parse_args()
    record = capture_source_vintage(
        args.file, logical_record_id=args.logical_record_id, provider=args.provider,
        source_endpoint=args.source_endpoint, instrument=args.instrument,
        timeframe=args.timeframe, retrieval_tool=args.retrieval_tool,
        retrieval_version=args.retrieval_version,
        request_fingerprint=args.request_fingerprint,
        source_version_id=args.source_version_id,
        published_at_utc=args.published_at_utc, revision_of=args.revision_of,
        artifact_root=args.artifact_root, registry_path=args.registry,
    )
    print(json.dumps({
        "version_id": record["version_id"],
        "logical_record_id": record["logical_record_id"],
        "sha256": record["sha256"],
        "first_seen_at_utc": record["first_seen_at_utc"],
        "published_at_utc": record["published_at_utc"],
        "publication_timestamp_status": record["publication_timestamp_status"],
        "availability_status": record["availability_status"],
        "point_in_time_verified": False,
        "advisory_only": True,
        "execution_authority": "none",
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
