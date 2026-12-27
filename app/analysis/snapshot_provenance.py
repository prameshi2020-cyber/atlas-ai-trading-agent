"""Offline, hash-chained registration for local research snapshots.

Registration proves only that these exact bytes were observed locally at
registered_at_utc. It does not prove upstream source identity, original capture
time, or historical point-in-time availability. The JSONL chain is tamper-
evident, not tamper-proof against an administrator who can rewrite the file.
"""
from __future__ import annotations

from contextlib import contextmanager
import csv
from datetime import datetime, timezone
import errno
import hashlib
import io
import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any, Iterator

DEFAULT_REGISTRY = Path(__file__).resolve().parents[2] / "data" / "research_snapshot_registry.jsonl"
_REQUIRED_COLUMNS = {"timestamp", "open", "high", "low", "close", "volume"}
_IMMUTABLE_FIELDS = (
    "snapshot_id", "relative_path", "symbol", "timeframe", "source",
    "sha256", "size_bytes", "row_count", "start_at", "end_at",
    "schema_sha256", "capture_tool", "capture_version",
)


def _canonical(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _aware_timestamp(raw: str, *, label: str) -> datetime:
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{label} is not a valid ISO-8601 timestamp") from exc
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must include a timezone offset")
    return value.astimezone(timezone.utc)


def _csv_metadata(file_bytes: bytes, filename: str) -> dict[str, Any]:
    timestamps: list[datetime] = []
    try:
        decoded = file_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{filename} must be UTF-8 CSV") from exc
    reader = csv.DictReader(io.StringIO(decoded, newline=""))
    columns = list(reader.fieldnames or [])
    if not _REQUIRED_COLUMNS.issubset(columns):
        raise ValueError(f"{filename} must contain OHLCV columns: {', '.join(sorted(_REQUIRED_COLUMNS))}")
    previous: datetime | None = None
    for line, row in enumerate(reader, start=2):
        stamp = _aware_timestamp(str(row.get("timestamp") or ""), label=f"{filename}:{line} timestamp")
        if previous is not None and stamp <= previous:
            raise ValueError(f"{filename}:{line} timestamp is not strictly increasing")
        previous = stamp
        timestamps.append(stamp)
        parsed_values: dict[str, float] = {}
        for field in ("open", "high", "low", "close", "volume"):
            raw_value = row.get(field)
            if raw_value is None or not str(raw_value).strip():
                raise ValueError(f"{filename}:{line} {field} must be non-empty")
            try:
                numeric_value = float(raw_value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{filename}:{line} {field} must be numeric") from exc
            if not math.isfinite(numeric_value):
                raise ValueError(f"{filename}:{line} {field} must be finite")
            parsed_values[field] = numeric_value
        for price_field in ("open", "high", "low", "close"):
            if parsed_values[price_field] <= 0.0:
                raise ValueError(f"{filename}:{line} {price_field} must be positive")
        if parsed_values["high"] < parsed_values["low"]:
            raise ValueError(f"{filename}:{line} high must be >= low")
        if parsed_values["high"] < max(parsed_values["open"], parsed_values["close"]):
            raise ValueError(f"{filename}:{line} high must be >= open and close")
        if parsed_values["low"] > min(parsed_values["open"], parsed_values["close"]):
            raise ValueError(f"{filename}:{line} low must be <= open and close")
        if parsed_values["volume"] < 0.0:
            raise ValueError(f"{filename}:{line} volume cannot be negative")
    if not timestamps:
        raise ValueError(f"{filename} contains no data rows")
    return {
        "row_count": len(timestamps),
        "start_at": timestamps[0].isoformat(),
        "end_at": timestamps[-1].isoformat(),
        "schema_sha256": _sha256(_canonical({"columns": columns})),
    }


@contextmanager
def _registry_lock(registry: Path) -> Iterator[None]:
    lock_path = registry.with_name(registry.name + ".lock")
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


def _load_snapshot_registry_unlocked(path: Path) -> list[dict[str, Any]]:
    """Read and fully verify the JSONL hash chain without acquiring the lock."""
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    previous_hash = "0" * 64
    seen_ids: set[str] = set()
    raw_bytes = path.read_bytes()
    if raw_bytes and not raw_bytes.endswith(b"\n"):
        raise ValueError("snapshot registry ends with an incomplete record")
    raw_lines = raw_bytes.splitlines()
    for line_number, raw in enumerate(raw_lines, start=1):
        if not raw.strip():
            raise ValueError(f"snapshot registry contains a blank line at {line_number}")
        try:
            record = json.loads(raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"snapshot registry line {line_number} is invalid JSON") from exc
        if not isinstance(record, dict):
            raise ValueError(f"snapshot registry line {line_number} must be an object")
        if type(record.get("record_version")) is not int or record["record_version"] != 1:
            raise ValueError(f"snapshot registry line {line_number} has an unsupported record_version")
        missing_fields = [field for field in _IMMUTABLE_FIELDS if field not in record]
        if missing_fields:
            raise ValueError(
                f"snapshot registry line {line_number} is missing immutable fields: {', '.join(missing_fields)}"
            )
        for field in ("snapshot_id", "relative_path", "symbol", "timeframe", "source", "capture_tool", "capture_version"):
            if not isinstance(record[field], str) or not record[field].strip():
                raise ValueError(f"snapshot registry line {line_number} has invalid {field}")
        for field in ("sha256", "schema_sha256"):
            if not isinstance(record[field], str) or re.fullmatch(r"[0-9a-f]{64}", record[field]) is None:
                raise ValueError(f"snapshot registry line {line_number} has invalid {field}")
        if type(record["size_bytes"]) is not int or record["size_bytes"] < 0:
            raise ValueError(f"snapshot registry line {line_number} has invalid size_bytes")
        if type(record["row_count"]) is not int or record["row_count"] <= 0:
            raise ValueError(f"snapshot registry line {line_number} has invalid row_count")
        if Path(record["relative_path"]).is_absolute() or ".." in Path(record["relative_path"]).parts:
            raise ValueError(f"snapshot registry line {line_number} has unsafe relative_path")
        start_at = _aware_timestamp(str(record.get("start_at", "")), label=f"line {line_number} start_at")
        end_at = _aware_timestamp(str(record.get("end_at", "")), label=f"line {line_number} end_at")
        if end_at < start_at:
            raise ValueError(f"snapshot registry line {line_number} has end_at before start_at")
        digest = record.get("record_hash")
        body = {key: value for key, value in record.items() if key != "record_hash"}
        if body.get("previous_record_hash") != previous_hash or digest != _sha256(_canonical(body)):
            raise ValueError(f"snapshot registry hash chain failed at line {line_number}")
        snapshot_id = record.get("snapshot_id")
        if not isinstance(snapshot_id, str) or not snapshot_id.strip() or snapshot_id in seen_ids:
            raise ValueError(f"snapshot registry has an empty or duplicate snapshot_id at line {line_number}")
        _aware_timestamp(str(record.get("registered_at_utc", "")), label=f"line {line_number} registered_at_utc")
        seen_ids.add(snapshot_id)
        records.append(record)
        previous_hash = str(digest)
    return records


def load_snapshot_registry(registry_path: str | Path = DEFAULT_REGISTRY) -> list[dict[str, Any]]:
    """Read and fully verify the JSONL hash chain; malformed/tampered data fails closed."""
    path = Path(registry_path).resolve()
    if path.name.lower() in {"atlas.db", "market_feed.sqlite"} or path.suffix.lower() != ".jsonl":
        raise ValueError("snapshot registry must be a dedicated .jsonl file, never a database")
    if not path.exists():
        return []
    with _registry_lock(path):
        return _load_snapshot_registry_unlocked(path)


def register_snapshot(
    file_path: str | Path,
    *,
    root: str | Path,
    snapshot_id: str,
    symbol: str,
    timeframe: str,
    source: str,
    capture_tool: str,
    capture_version: str,
    registry_path: str | Path = DEFAULT_REGISTRY,
) -> dict[str, Any]:
    """Register one existing local CSV snapshot once; conflicting IDs are rejected."""
    root_path = Path(root).resolve()
    source_path = Path(file_path).resolve()
    try:
        relative_path = source_path.relative_to(root_path).as_posix()
    except ValueError as exc:
        raise ValueError("snapshot file must be inside the declared data root") from exc
    if not source_path.is_file() or source_path.suffix.lower() != ".csv":
        raise ValueError("snapshot must be an existing CSV file")
    values = {"snapshot_id": snapshot_id, "symbol": symbol, "timeframe": timeframe,
              "source": source, "capture_tool": capture_tool, "capture_version": capture_version}
    if any(not isinstance(value, str) or not value.strip() for value in values.values()):
        raise ValueError("snapshot_id, symbol, timeframe, source, capture_tool, and capture_version are required")
    if symbol != symbol.strip().upper() or not symbol.replace("_", "").isalnum():
        raise ValueError("symbol must be uppercase alphanumeric text")
    if not timeframe.strip() or any(ch.isspace() for ch in timeframe):
        raise ValueError("timeframe must be a non-empty token")
    registry = Path(registry_path).resolve()
    if registry.name.lower() in {"atlas.db", "market_feed.sqlite"} or registry.suffix.lower() != ".jsonl":
        raise ValueError("snapshot registry must be a dedicated .jsonl file, never a database")

    file_bytes = source_path.read_bytes()
    metadata = _csv_metadata(file_bytes, source_path.name)
    immutable = {
        "snapshot_id": snapshot_id, "relative_path": relative_path,
        "symbol": symbol, "timeframe": timeframe, "source": source,
        "sha256": _sha256(file_bytes), "size_bytes": len(file_bytes),
        **metadata, "capture_tool": capture_tool, "capture_version": capture_version,
    }
    with _registry_lock(registry):
        existing = _load_snapshot_registry_unlocked(registry)
        for record in existing:
            if record["snapshot_id"] == snapshot_id:
                if all(record.get(key) == immutable[key] for key in _IMMUTABLE_FIELDS):
                    return record
                raise ValueError(f"snapshot_id {snapshot_id!r} already exists with different content or metadata")
        previous_hash = existing[-1]["record_hash"] if existing else "0" * 64
        body = {
            "record_version": 1,
            **immutable,
            "registered_at_utc": datetime.now(timezone.utc).isoformat(),
            "previous_record_hash": previous_hash,
        }
        record = {**body, "record_hash": _sha256(_canonical(body))}
        registry.parent.mkdir(parents=True, exist_ok=True)
        with registry.open("ab") as handle:
            handle.write(_canonical(record) + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        return record


def find_registered_snapshot(
    records: list[dict[str, Any]], *, relative_path: str, symbol: str,
    timeframe: str, sha256: str, size_bytes: int,
) -> dict[str, Any] | None:
    """Return the latest chain-verified record matching the exact current file bytes."""
    matches = [record for record in records if
               record.get("relative_path") == relative_path and
               record.get("symbol") == symbol and record.get("timeframe") == timeframe and
               record.get("sha256") == sha256 and record.get("size_bytes") == size_bytes]
    return matches[-1] if matches else None
