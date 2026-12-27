"""Append-only source-vintage capture and as-of resolution for research artifacts.

A capture timestamp is assigned by this process at ingestion time. Provider
publication timestamps are retained as unverified source claims. This module
does not authenticate providers or establish trusted-clock attestation.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Iterator

from app.analysis.snapshot_provenance import _aware_timestamp, _canonical, _sha256

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ARTIFACT_ROOT = ROOT / "data" / "research_source_vintages"
DEFAULT_REGISTRY = ROOT / "data" / "research_source_vintages.jsonl"


@contextmanager
def _lock(path: Path) -> Iterator[None]:
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            deadline = time.monotonic() + 30.0
            while True:
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EDEADLK) or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _required_text(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be non-empty text")
    return value.strip()


def _safe_registry(path: str | Path) -> Path:
    result = Path(path).resolve()
    if result.suffix.lower() != ".jsonl" or result.name.lower() in {"atlas.db", "market_feed.sqlite"}:
        raise ValueError("source-vintage registry must be a dedicated .jsonl file")
    return result


def _load_source_vintage_registry_unlocked(
    registry: Path,
    *,
    root: Path,
    verify_artifacts: bool = True,
) -> list[dict[str, Any]]:
    """Validate the full append-only hash chain without acquiring the registry lock."""
    if not registry.exists():
        return []
    raw_bytes = registry.read_bytes()
    if raw_bytes and not raw_bytes.endswith(b"\n"):
        raise ValueError("source-vintage registry ends with an incomplete record")
    records: list[dict[str, Any]] = []
    previous_hash = "0" * 64
    versions: dict[str, dict[str, Any]] = {}
    latest_by_logical: dict[str, str] = {}
    first_seen_by_logical: dict[str, datetime] = {}
    for line_number, raw in enumerate(raw_bytes.splitlines(), start=1):
        if not raw.strip():
            raise ValueError(f"source-vintage registry has a blank line at {line_number}")
        try:
            record = json.loads(raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"source-vintage registry line {line_number} is invalid JSON") from exc
        if not isinstance(record, dict):
            raise ValueError(f"source-vintage registry line {line_number} must be an object")
        required_fields = (
            "record_version", "version_id", "logical_record_id", "sha256",
            "provider", "source_endpoint", "instrument", "timeframe",
            "source_version_id", "published_at_utc", "retrieval_tool",
            "retrieval_version", "request_fingerprint", "revision_of",
            "artifact_path", "size_bytes", "first_seen_at_utc",
            "publication_timestamp_status", "availability_status",
            "point_in_time_verified", "previous_record_hash", "record_hash",
        )
        missing_fields = [field for field in required_fields if field not in record]
        if missing_fields:
            raise ValueError(
                f"source-vintage registry line {line_number} is missing fields: {', '.join(missing_fields)}"
            )
        optional_fields = {"collector_fetched_at_utc", "collector_timestamp_status"}
        extra_fields = sorted(set(record) - set(required_fields) - optional_fields)
        if extra_fields:
            raise ValueError(
                f"source-vintage registry line {line_number} has unknown fields: {', '.join(extra_fields)}"
            )
        has_collector_time = "collector_fetched_at_utc" in record
        has_collector_status = "collector_timestamp_status" in record
        if has_collector_time != has_collector_status:
            raise ValueError(f"source-vintage collector timestamp fields are incomplete at line {line_number}")
        if has_collector_status and record["collector_timestamp_status"] != "LOCAL_COLLECTOR_REPORTED_UNVERIFIED":
            raise ValueError(f"source-vintage collector timestamp status is invalid at line {line_number}")
        if type(record["record_version"]) is not int or record["record_version"] != 1:
            raise ValueError(f"source-vintage unsupported record_version at line {line_number}")
        for field in (
            "version_id", "logical_record_id", "provider", "source_endpoint",
            "instrument", "timeframe", "retrieval_tool", "retrieval_version",
            "request_fingerprint", "artifact_path",
        ):
            if not isinstance(record[field], str) or not record[field].strip():
                raise ValueError(f"source-vintage invalid {field} at line {line_number}")
        for field in ("sha256", "record_hash", "previous_record_hash"):
            if not isinstance(record[field], str) or re.fullmatch(r"[0-9a-f]{64}", record[field]) is None:
                raise ValueError(f"source-vintage invalid {field} at line {line_number}")
        if re.fullmatch(r"sv-[0-9a-f]{24}", record["version_id"]) is None:
            raise ValueError(f"source-vintage invalid version_id at line {line_number}")
        if record["instrument"] != record["instrument"].upper():
            raise ValueError(f"source-vintage instrument must be uppercase at line {line_number}")
        if record["published_at_utc"] is not None and not isinstance(record["published_at_utc"], str):
            raise ValueError(f"source-vintage invalid published_at_utc at line {line_number}")
        if type(record["size_bytes"]) is not int or record["size_bytes"] < 0:
            raise ValueError(f"source-vintage invalid size_bytes at line {line_number}")
        if record["point_in_time_verified"] is not False:
            raise ValueError(f"source-vintage point_in_time_verified must remain false at line {line_number}")
        if record["availability_status"] != "LOCAL_CAPTURE_OBSERVED":
            raise ValueError(f"source-vintage invalid availability_status at line {line_number}")
        expected_publication_status = (
            "PROVIDER_DECLARED_UNVERIFIED" if record["published_at_utc"] is not None else "NOT_PROVIDED"
        )
        if record["publication_timestamp_status"] != expected_publication_status:
            raise ValueError(f"source-vintage publication timestamp status mismatch at line {line_number}")
        if record["source_version_id"] is not None and (
            not isinstance(record["source_version_id"], str) or not record["source_version_id"].strip()
        ):
            raise ValueError(f"source-vintage invalid source_version_id at line {line_number}")
        if record["revision_of"] is not None and (
            not isinstance(record["revision_of"], str) or not record["revision_of"].strip()
        ):
            raise ValueError(f"source-vintage invalid revision_of at line {line_number}")
        expected_artifact_path = (Path("objects") / f"{record['sha256']}.bin").as_posix()
        if record["artifact_path"].replace("\\", "/") != expected_artifact_path:
            raise ValueError(f"source-vintage artifact path does not match content hash at line {line_number}")
        body = {key: value for key, value in record.items() if key != "record_hash"}
        if record.get("previous_record_hash") != previous_hash or record.get("record_hash") != _sha256(_canonical(body)):
            raise ValueError(f"source-vintage hash chain failed at line {line_number}")
        identity_fields = (
            "logical_record_id", "sha256", "provider", "source_endpoint",
            "instrument", "timeframe", "source_version_id", "published_at_utc",
            "retrieval_tool", "retrieval_version", "request_fingerprint", "revision_of",
        )
        if has_collector_time:
            _aware_timestamp(
                str(record["collector_fetched_at_utc"]),
                label=f"line {line_number} collector_fetched_at_utc",
            )
            identity_fields = (*identity_fields, "collector_fetched_at_utc")
        expected_version_id = "sv-" + _sha256(
            _canonical({field: record[field] for field in identity_fields})
        )[:24]
        if record["version_id"] != expected_version_id:
            raise ValueError(f"source-vintage version_id does not match immutable identity at line {line_number}")
        version_id = record.get("version_id")
        logical_id = record.get("logical_record_id")
        if not isinstance(version_id, str) or not version_id or version_id in versions:
            raise ValueError(f"source-vintage duplicate or invalid version_id at line {line_number}")
        if not isinstance(logical_id, str) or not logical_id:
            raise ValueError(f"source-vintage invalid logical_record_id at line {line_number}")
        first_seen = _aware_timestamp(str(record.get("first_seen_at_utc", "")), label=f"line {line_number} first_seen_at_utc")
        if has_collector_time:
            collector_fetched = _aware_timestamp(
                str(record["collector_fetched_at_utc"]),
                label=f"line {line_number} collector_fetched_at_utc",
            )
            if collector_fetched > first_seen:
                raise ValueError(f"source-vintage collector timestamp is later than first-seen time at line {line_number}")
        previous_seen = first_seen_by_logical.get(logical_id)
        if previous_seen is not None and first_seen <= previous_seen:
            raise ValueError(f"source-vintage first-seen timestamps are not increasing at line {line_number}")
        first_seen_by_logical[logical_id] = first_seen
        published = record.get("published_at_utc")
        if published is not None:
            _aware_timestamp(str(published), label=f"line {line_number} published_at_utc")
        parent = record.get("revision_of")
        expected_parent = latest_by_logical.get(logical_id)
        if parent != expected_parent:
            raise ValueError(f"source-vintage revision chain is invalid at line {line_number}")
        versions[version_id] = record
        latest_by_logical[logical_id] = version_id
        records.append(record)
        previous_hash = record["record_hash"]
        if verify_artifacts:
            relative = Path(str(record.get("artifact_path", "")))
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError(f"source-vintage artifact path escapes root at line {line_number}")
            artifact = (root / relative).resolve()
            try:
                artifact.relative_to(root)
            except ValueError as exc:
                raise ValueError(f"source-vintage artifact path escapes root at line {line_number}") from exc
            if not artifact.is_file():
                raise ValueError(f"source-vintage artifact is missing at line {line_number}")
            data = artifact.read_bytes()
            if len(data) != record.get("size_bytes") or _sha256(data) != record.get("sha256"):
                raise ValueError(f"source-vintage artifact integrity failed at line {line_number}")
    return records


def load_source_vintage_registry(
    registry_path: str | Path = DEFAULT_REGISTRY,
    *,
    artifact_root: str | Path = DEFAULT_ARTIFACT_ROOT,
    verify_artifacts: bool = True,
) -> list[dict[str, Any]]:
    """Validate the full append-only hash chain and, by default, every stored object."""
    registry = _safe_registry(registry_path)
    root = Path(artifact_root).resolve()
    if not registry.exists():
        return []
    with _lock(registry):
        return _load_source_vintage_registry_unlocked(
            registry, root=root, verify_artifacts=verify_artifacts
        )


def capture_source_vintage(
    source_file: str | Path,
    *,
    logical_record_id: str,
    provider: str,
    source_endpoint: str,
    instrument: str,
    timeframe: str,
    retrieval_tool: str,
    retrieval_version: str,
    request_fingerprint: str,
    source_version_id: str | None = None,
    published_at_utc: str | None = None,
    collector_fetched_at_utc: str | None = None,
    revision_of: str | None = None,
    revision_of_latest: bool = False,
    artifact_root: str | Path = DEFAULT_ARTIFACT_ROOT,
    registry_path: str | Path = DEFAULT_REGISTRY,
) -> dict[str, Any]:
    """Capture exact bytes now; never accepts a caller-supplied first-seen timestamp."""
    if not isinstance(revision_of_latest, bool):
        raise ValueError("revision_of_latest must be a boolean")
    if revision_of is not None and revision_of_latest:
        raise ValueError("revision_of and revision_of_latest are mutually exclusive")
    source = Path(source_file).resolve()
    if not source.is_file():
        raise FileNotFoundError(source)
    logical_record_id = _required_text(logical_record_id, "logical_record_id")
    provider = _required_text(provider, "provider")
    source_endpoint = _required_text(source_endpoint, "source_endpoint")
    instrument = _required_text(instrument, "instrument").upper()
    timeframe = _required_text(timeframe, "timeframe")
    retrieval_tool = _required_text(retrieval_tool, "retrieval_tool")
    retrieval_version = _required_text(retrieval_version, "retrieval_version")
    request_fingerprint = _required_text(request_fingerprint, "request_fingerprint")
    if source_version_id is not None:
        source_version_id = _required_text(source_version_id, "source_version_id")
    if published_at_utc is not None:
        published_at_utc = _aware_timestamp(published_at_utc, label="published_at_utc").isoformat()
    if collector_fetched_at_utc is not None:
        collector_fetched_at_utc = _aware_timestamp(
            collector_fetched_at_utc, label="collector_fetched_at_utc"
        ).isoformat()
        if _aware_timestamp(collector_fetched_at_utc, label="collector_fetched_at_utc") > datetime.now(timezone.utc):
            raise ValueError("collector_fetched_at_utc cannot be in the future")

    payload = source.read_bytes()
    digest = _sha256(payload)
    size = len(payload)
    registry = _safe_registry(registry_path)
    object_rel = Path("objects") / f"{digest}.bin"

    with _lock(registry):
        root_input = Path(artifact_root)
        root_input.mkdir(parents=True, exist_ok=True)
        root = root_input.resolve()
        object_path = root / object_rel
        try:
            object_path.resolve().relative_to(root)
        except ValueError as exc:
            raise ValueError("content-addressed artifact path escapes artifact root") from exc
        records = _load_source_vintage_registry_unlocked(registry, root=root)
        logical_records = [r for r in records if r["logical_record_id"] == logical_record_id]
        latest = logical_records[-1] if logical_records else None
        effective_revision_of = (
            (latest["version_id"] if latest else None)
            if revision_of_latest
            else revision_of
        )
        if latest and latest["sha256"] == digest:
            same = all(latest.get(key) == value for key, value in {
                "provider": provider, "source_endpoint": source_endpoint,
                "instrument": instrument, "timeframe": timeframe,
                "retrieval_tool": retrieval_tool, "retrieval_version": retrieval_version,
                "request_fingerprint": request_fingerprint,
                "source_version_id": source_version_id, "published_at_utc": published_at_utc,
            }.items())
            collector_metadata_complete = (
                collector_fetched_at_utc is None
                or latest.get("collector_fetched_at_utc") is not None
            )
            if same and collector_metadata_complete and effective_revision_of in (None, latest["version_id"]):
                return latest
        expected_parent = latest["version_id"] if latest else None
        if effective_revision_of != expected_parent:
            raise ValueError(
                "revision_of must equal the latest version_id for this logical_record_id "
                f"(expected {expected_parent!r})"
            )
        observed_dt = datetime.now(timezone.utc)
        if latest and observed_dt <= _aware_timestamp(
            latest["first_seen_at_utc"], label="latest first_seen_at_utc"
        ):
            raise ValueError("system clock did not advance beyond the latest observed version")
        observed = observed_dt.isoformat()
        identity = {
            "logical_record_id": logical_record_id, "sha256": digest,
            "provider": provider, "source_endpoint": source_endpoint,
            "instrument": instrument, "timeframe": timeframe,
            "source_version_id": source_version_id, "published_at_utc": published_at_utc,
            "retrieval_tool": retrieval_tool, "retrieval_version": retrieval_version,
            "request_fingerprint": request_fingerprint,
            "revision_of": expected_parent,
        }
        if collector_fetched_at_utc is not None:
            identity["collector_fetched_at_utc"] = collector_fetched_at_utc
        version_id = "sv-" + _sha256(_canonical(identity))[:24]
        if any(r["version_id"] == version_id for r in records):
            raise ValueError("source-vintage version ID collision or duplicate revision")

        # Complete all deterministic validation before persisting a content object.
        if not object_path.exists():
            object_path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary_name = tempfile.mkstemp(prefix="capture-", dir=object_path.parent)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                Path(temporary_name).replace(object_path)
            finally:
                if Path(temporary_name).exists():
                    Path(temporary_name).unlink()
        elif _sha256(object_path.read_bytes()) != digest:
            raise ValueError("content-addressed artifact path already exists with different bytes")

        body = {
            "record_version": 1,
            "version_id": version_id,
            **identity,
            **(
                {"collector_timestamp_status": "LOCAL_COLLECTOR_REPORTED_UNVERIFIED"}
                if collector_fetched_at_utc is not None else {}
            ),
            "artifact_path": object_rel.as_posix(),
            "size_bytes": size,
            "first_seen_at_utc": observed,
            "publication_timestamp_status": (
                "PROVIDER_DECLARED_UNVERIFIED" if published_at_utc else "NOT_PROVIDED"
            ),
            "availability_status": "LOCAL_CAPTURE_OBSERVED",
            "point_in_time_verified": False,
            "previous_record_hash": records[-1]["record_hash"] if records else "0" * 64,
        }
        record = {**body, "record_hash": _sha256(_canonical(body))}
        registry.parent.mkdir(parents=True, exist_ok=True)
        with registry.open("ab") as handle:
            handle.write(_canonical(record) + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        return record


def resolve_source_vintage_as_of(
    records: list[dict[str, Any]],
    *,
    logical_record_id: str,
    decision_cutoff_utc: str,
) -> dict[str, Any] | None:
    """Return the latest observed revision no later than the requested cutoff."""
    cutoff = _aware_timestamp(decision_cutoff_utc, label="decision_cutoff_utc")
    eligible = [
        record for record in records
        if record.get("logical_record_id") == logical_record_id
        and _aware_timestamp(str(record["first_seen_at_utc"]), label="first_seen_at_utc") <= cutoff
    ]
    if not eligible:
        return None
    eligible.sort(key=lambda item: _aware_timestamp(item["first_seen_at_utc"], label="first_seen_at_utc"))
    observed_times = [
        _aware_timestamp(item["first_seen_at_utc"], label="first_seen_at_utc")
        for item in eligible
    ]
    if len(set(observed_times)) != len(observed_times):
        raise ValueError("ambiguous source-vintage versions share the same first-seen timestamp")
    result = eligible[-1]
    return {**result, "as_of_cutoff_utc": cutoff.isoformat(), "point_in_time_verified": False}
