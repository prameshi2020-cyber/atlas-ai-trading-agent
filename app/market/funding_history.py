"""Public Gate.io perpetual funding-rate history storage (research only)."""
from __future__ import annotations

import asyncio
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB = ROOT / "data" / "derivatives" / "funding_history.sqlite"
BASE_URL = "https://api.gateio.ws/api/v4"
DEFAULT_SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")


class FundingResponseLimitReached(ValueError):
    """Raised when a provider response may have been truncated at its limit."""


def _contract(symbol: str) -> str:
    value = symbol.strip().upper().replace("/", "").replace("_", "")
    if not value.endswith("USDT") or len(value) <= 4 or not value[:-4].isalnum():
        raise ValueError(f"Unsupported USDT perpetual symbol: {symbol!r}")
    return value[:-4] + "_USDT"


def normalize_funding_rows(symbol: str, rows: Any, *, fetched_at: str | None = None) -> list[dict[str, Any]]:
    if not isinstance(rows, list):
        raise ValueError("funding history response must be a list")
    fetched = fetched_at or datetime.now(timezone.utc).isoformat()
    result = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            stamp = int(row.get("t"))
            rate = float(row.get("r"))
        except (TypeError, ValueError, OverflowError):
            continue
        if stamp <= 0 or not math.isfinite(rate) or abs(rate) > 0.10 or stamp in seen:
            continue
        seen.add(stamp)
        result.append({
            "symbol": symbol.strip().upper(),
            "timestamp": stamp,
            "funding_rate": rate,
            "fetched_at": fetched,
        })
    return sorted(result, key=lambda item: item["timestamp"])


async def fetch_symbol_with_provenance(
    client: httpx.AsyncClient,
    symbol: str,
    *,
    limit: int = 1000,
    from_timestamp: int | None = None,
    to_timestamp: int | None = None,
) -> dict[str, Any]:
    """Fetch one exact response and return its raw bytes plus provenance metadata.

    This function performs a network request only when explicitly called.
    It does not persist the raw response or write to any database.
    """
    import json
    from datetime import datetime, timezone
    from app.market.funding_provenance import build_funding_source_provenance

    for name, value in (("from_timestamp", from_timestamp), ("to_timestamp", to_timestamp)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value <= 0):
            raise ValueError(f"{name} must be a positive integer Unix timestamp or None")
    if from_timestamp is not None and to_timestamp is not None and to_timestamp < from_timestamp:
        raise ValueError("to_timestamp must be >= from_timestamp")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise ValueError("limit must be an integer between 1 and 1000")

    endpoint = "/futures/usdt/funding_rate"
    params: dict[str, Any] = {"contract": _contract(symbol), "limit": limit}
    if from_timestamp is not None:
        params["from"] = from_timestamp
    if to_timestamp is not None:
        params["to"] = to_timestamp

    response = await client.get(endpoint, params=params)
    response.raise_for_status()
    raw_response = response.content
    if not isinstance(raw_response, bytes) or not raw_response:
        raise ValueError("provider response did not expose non-empty raw bytes")
    decoded = json.loads(raw_response)
    if not isinstance(decoded, list):
        raise ValueError("funding history response must be a list")
    if len(decoded) >= limit:
        raise FundingResponseLimitReached(
            "funding response reached the requested limit; completeness is ambiguous, "
            "so split the time window before persisting"
        )
    fetched_at = datetime.now(timezone.utc)
    records = normalize_funding_rows(symbol, decoded, fetched_at=fetched_at.isoformat())
    provenance = build_funding_source_provenance(
        symbol=symbol,
        settlement="usdt",
        endpoint=endpoint,
        requested_from=from_timestamp,
        requested_to=to_timestamp,
        fetched_at=fetched_at,
        raw_response=raw_response,
    )
    return {
        "records": records,
        "provenance": provenance,
        "request_params": params,
        "raw_response": raw_response,
    }


async def fetch_symbol_with_provenance_adaptive(
    client: httpx.AsyncClient,
    symbol: str,
    *,
    from_timestamp: int,
    to_timestamp: int,
    limit: int = 1000,
    boundary_semantics: str | None = None,
    max_depth: int = 20,
) -> dict[str, Any]:
    """Fetch a bounded range, recursively splitting limit-saturated responses.

    This opt-in helper requires an explicit caller acknowledgement that the
    provider treats both range bounds as inclusive. Gate.io's public docs do
    not currently settle that detail, so the normal collector does not call
    this helper. Each leaf response retains its own raw bytes and provenance.
    """
    if boundary_semantics != "inclusive":
        raise ValueError(
            "adaptive pagination is disabled until boundary_semantics='inclusive' "
            "is explicitly acknowledged"
        )
    for name, value in (("from_timestamp", from_timestamp), ("to_timestamp", to_timestamp)):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"{name} must be a positive integer Unix timestamp")
    if to_timestamp < from_timestamp:
        raise ValueError("to_timestamp must be >= from_timestamp")
    if isinstance(max_depth, bool) or not isinstance(max_depth, int) or not 0 <= max_depth <= 30:
        raise ValueError("max_depth must be an integer between 0 and 30")

    async def fetch_range(start: int, end: int, depth: int) -> list[dict[str, Any]]:
        try:
            batch = await fetch_symbol_with_provenance(
                client, symbol, limit=limit,
                from_timestamp=start, to_timestamp=end,
            )
            return [batch]
        except FundingResponseLimitReached:
            if depth >= max_depth or end - start < 1:
                raise FundingResponseLimitReached(
                    f"funding response remains saturated at minimum safe range [{start}, {end}]"
                )
            midpoint = start + (end - start) // 2
            # Under the explicitly acknowledged inclusive-bound contract,
            # split into disjoint integer-second ranges with no overlap.
            left = await fetch_range(start, midpoint, depth + 1)
            right = await fetch_range(midpoint + 1, end, depth + 1)
            return left + right

    batches = await fetch_range(from_timestamp, to_timestamp, 0)
    by_timestamp: dict[int, dict[str, Any]] = {}
    for batch in batches:
        for record in batch["records"]:
            by_timestamp[record["timestamp"]] = record
    return {
        "records": [by_timestamp[key] for key in sorted(by_timestamp)],
        "source_batches": batches,
        "pagination": {
            "strategy": "recursive_binary_split",
            "boundary_semantics": "inclusive",
            "leaf_batch_count": len(batches),
        },
    }


async def fetch_symbol(
    client: httpx.AsyncClient,
    symbol: str,
    *,
    limit: int = 1000,
    from_timestamp: int | None = None,
    to_timestamp: int | None = None,
) -> list[dict[str, Any]]:
    """Legacy fetch path; provenance capture stays explicitly opt-in."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise ValueError("limit must be an integer between 1 and 1000")
    params: dict[str, Any] = {"contract": _contract(symbol), "limit": limit}
    if from_timestamp is not None:
        params["from"] = int(from_timestamp)
    if to_timestamp is not None:
        params["to"] = int(to_timestamp)
    response = await client.get("/futures/usdt/funding_rate", params=params)
    response.raise_for_status()
    decoded = response.json()
    if not isinstance(decoded, list):
        raise ValueError("funding history response must be a list")
    if len(decoded) >= limit:
        raise FundingResponseLimitReached(
            "funding response reached the requested limit; completeness is ambiguous, "
            "so split the time window before persisting"
        )
    return normalize_funding_rows(symbol, decoded)


def funding_time_windows(start: int, end: int, *, chunk_days: int = 30) -> list[tuple[int, int]]:
    """Split a funding-history range into bounded, contiguous UTC windows."""
    if (
        isinstance(start, bool) or not isinstance(start, int)
        or isinstance(end, bool) or not isinstance(end, int)
        or start <= 0 or end < start
    ):
        raise ValueError("start and end must be positive integer Unix timestamps with end >= start")
    if isinstance(chunk_days, bool) or not isinstance(chunk_days, int) or not 1 <= chunk_days <= 180:
        raise ValueError("chunk_days must be an integer between 1 and 180")
    chunk_seconds = chunk_days * 86400
    windows = []
    cursor = int(start)
    end = int(end)
    while cursor <= end:
        window_end = min(cursor + chunk_seconds - 1, end)
        windows.append((cursor, window_end))
        cursor = window_end + 1
    return windows


async def collect_funding_history(
    symbols: tuple[str, ...] = DEFAULT_SYMBOLS,
    *,
    from_timestamp: int | None = None,
    to_timestamp: int | None = None,
    include_provenance: bool = False,
) -> dict[str, Any]:
    """Collect rows; provenance capture is opt-in and remains memory-only."""
    headers = {"Accept": "application/json", "User-Agent": "ATLAS-Research/1.0"}
    records: list[dict[str, Any]] = []
    source_batches: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    for name, value in (("from_timestamp", from_timestamp), ("to_timestamp", to_timestamp)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value <= 0):
            raise ValueError(f"{name} must be a positive integer Unix timestamp or None")
    if from_timestamp is not None and to_timestamp is not None and to_timestamp < from_timestamp:
        raise ValueError("to_timestamp must be >= from_timestamp")
    requested_to = to_timestamp if to_timestamp is not None else int(datetime.now(timezone.utc).timestamp())

    async with httpx.AsyncClient(base_url=BASE_URL, headers=headers, timeout=20.0) as client:
        # Use conservative 30-day windows. Funding intervals can vary by contract;
        # 90-day windows can approach/exceed the 1,000-row response limit on denser
        # schedules. The adapter still validates every returned timestamp and raw row.
        for symbol in symbols:
            try:
                windows = (
                    [(None, requested_to)] if from_timestamp is None
                    else funding_time_windows(from_timestamp, requested_to)
                )
                symbol_records: list[dict[str, Any]] = []
                symbol_source_batches: list[dict[str, Any]] = []
                for window_start, window_end in windows:
                    if include_provenance:
                        batch = await fetch_symbol_with_provenance(
                            client, symbol, from_timestamp=window_start, to_timestamp=window_end
                        )
                        symbol_records.extend(batch["records"])
                        # Raw bytes are returned to the caller but are not persisted.
                        symbol_source_batches.append({
                            "provenance": batch["provenance"],
                            "request_params": batch["request_params"],
                            "raw_response": batch["raw_response"],
                            # Keep each normalized event beside the exact response
                            # that supports it; the aggregate records list alone
                            # cannot safely be split back across pagination batches.
                            "records": batch["records"],
                        })
                    else:
                        symbol_records.extend(await fetch_symbol(
                            client, symbol, from_timestamp=window_start, to_timestamp=window_end
                        ))
                    if from_timestamp is not None:
                        await asyncio.sleep(0.15)
                # Avoid boundary duplicates before adding a symbol's complete history.
                unique = {row["timestamp"]: row for row in symbol_records}
                records.extend(unique[key] for key in sorted(unique))
                # Publish a symbol's source batches only after every requested
                # window completed; never expose a partial batch set as complete.
                source_batches.extend(symbol_source_batches)
            except Exception as exc:
                errors[symbol] = f"{type(exc).__name__}: {str(exc)[:180]}"
            await asyncio.sleep(0.25)

    payload = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "provider": "Gate.io public perpetual funding history",
        "mode": "read_only",
        "requested_from": from_timestamp,
        "requested_to": requested_to,
        "records": records,
        "errors": errors,
    }
    if include_provenance:
        payload["source_batches"] = source_batches
        payload["provenance_mode"] = "raw_bytes_in_memory_not_persisted"
    return payload


def write_funding_history(payload: dict[str, Any], path: str | Path = DEFAULT_DB) -> dict[str, int]:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(destination, timeout=15)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS funding_rates (
                symbol TEXT NOT NULL,
                timestamp INTEGER NOT NULL,
                funding_rate REAL NOT NULL,
                fetched_at TEXT NOT NULL,
                PRIMARY KEY(symbol, timestamp)
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_funding_symbol_time ON funding_rates(symbol, timestamp)")
        inserted = 0
        per_symbol: dict[str, int] = {}
        for row in payload.get("records", []):
            if not isinstance(row, dict):
                continue
            symbol = str(row.get("symbol", "")).strip().upper()
            stamp = row.get("timestamp")
            rate = row.get("funding_rate")
            fetched = str(row.get("fetched_at") or payload.get("generated_at") or datetime.now(timezone.utc).isoformat())
            if not symbol or isinstance(stamp, bool) or not isinstance(stamp, int) or stamp <= 0:
                continue
            if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not math.isfinite(float(rate)) or abs(float(rate)) > 0.10:
                continue
            cursor = conn.execute(
                "INSERT OR IGNORE INTO funding_rates(symbol,timestamp,funding_rate,fetched_at) VALUES(?,?,?,?)",
                (symbol, stamp, float(rate), fetched),
            )
            inserted += cursor.rowcount
            per_symbol[symbol] = per_symbol.get(symbol, 0) + cursor.rowcount
        conn.execute("""
            DELETE FROM funding_rates WHERE rowid NOT IN (
                SELECT rowid FROM funding_rates AS recent
                WHERE recent.symbol = funding_rates.symbol
                ORDER BY recent.timestamp DESC LIMIT 5000
            )
        """)
        conn.commit()
        return {"inserted": inserted, "symbols_updated": len(per_symbol), "total_rows": int(conn.execute("SELECT COUNT(*) FROM funding_rates").fetchone()[0])}
    finally:
        conn.close()


def assess_funding_coverage(quality: dict[str, Any], symbols: tuple[str, ...], start, end, *, bar_tolerance_seconds: int = 3600):
    """Flag missing settlement-history windows relative to the simulated candle span."""
    import pandas as pd

    start_epoch = int(pd.Timestamp(start).timestamp())
    end_epoch = int(pd.Timestamp(end).timestamp())
    coverage = {}
    incomplete = []
    for raw_symbol in symbols:
        symbol = raw_symbol.strip().upper()
        item = quality.get("ranges", {}).get(symbol, {})
        first = item.get("first_timestamp")
        last = item.get("last_timestamp")
        interval = item.get("median_interval_seconds")
        reasons = []
        if first is None or last is None or interval is None or interval <= 0:
            reasons.append("missing funding history or interval metadata")
        else:
            if first - interval > start_epoch + bar_tolerance_seconds:
                reasons.append("early simulation window is not covered")
            if last < end_epoch - interval - bar_tolerance_seconds:
                reasons.append("late simulation window is not covered")
        coverage[symbol] = {
            "first_timestamp": first,
            "last_timestamp": last,
            "median_interval_seconds": interval,
            "complete": not reasons,
            "reasons": reasons,
        }
        if reasons:
            incomplete.append(symbol)
    result = dict(quality)
    result["coverage"] = coverage
    result["coverage_status"] = "HEALTHY" if not incomplete and quality.get("status") == "HEALTHY" else ("PARTIAL" if quality.get("rows", 0) else "MISSING")
    result["coverage_incomplete_symbols"] = incomplete
    result["status"] = result["coverage_status"]
    return result


def load_funding_history(path: str | Path = DEFAULT_DB, symbols: tuple[str, ...] = DEFAULT_SYMBOLS):
    """Load historical settled rates in SQLite read-only mode."""
    import pandas as pd

    source = Path(path)
    if not source.is_file():
        return {}, {"status": "MISSING", "rows": 0, "symbols": {}}
    uri = f"file:{source.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "funding_rates" not in tables:
            return {}, {"status": "MISSING", "rows": 0, "symbols": {}}
        output: dict[str, list[tuple[pd.Timestamp, float]]] = {}
        counts: dict[str, int] = {}
        for symbol in symbols:
            rows = conn.execute(
                "SELECT timestamp,funding_rate FROM funding_rates WHERE symbol=? ORDER BY timestamp",
                (symbol.upper(),),
            ).fetchall()
            output[symbol.upper()] = [
                (pd.Timestamp(int(stamp), unit="s", tz="UTC"), float(rate))
                for stamp, rate in rows
            ]
            counts[symbol.upper()] = len(rows)
        total = sum(counts.values())
        ranges = {}
        for symbol, events in output.items():
            stamps = [int(stamp.timestamp()) for stamp, _ in events]
            intervals = [b-a for a,b in zip(stamps, stamps[1:]) if b>a]
            ranges[symbol] = {
                "first_timestamp": stamps[0] if stamps else None,
                "last_timestamp": stamps[-1] if stamps else None,
                "median_interval_seconds": int(sorted(intervals)[len(intervals)//2]) if intervals else None,
            }
        return output, {"status": "HEALTHY" if all(counts.values()) else ("PARTIAL" if total else "MISSING"),
                        "rows": total, "symbols": counts, "ranges": ranges}
    finally:
        conn.close()
