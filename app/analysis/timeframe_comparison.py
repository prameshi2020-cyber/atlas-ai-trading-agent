"""Standalone, strictly read-only Multi-Timeframe & Soak-Phase
Comparative Analyzer for ATLAS.

Opens the SQLite database exclusively in read-only URI mode
(``file:...?mode=ro``, ``uri=True``) — the convention shared by
:mod:`app.analysis.symbol_breakdown`,
:mod:`app.analysis.friction_breakeven`, and
:mod:`app.analysis.equity_curve` — so the source database is never
modified and no ``-wal``/``-shm``/``-journal`` sidecars are created.
No other analysis module is required: if ``resample_backtest`` (or
any table) is absent, the affected structures simply come back
empty/zeroed.

Computations:

* **Phase comparison** — CLOSED ``trade_journal`` rows split into
  ``pre_boundary`` (parsed ``exit_time < phase_boundary_time``) and
  ``post_boundary`` (``>=``), plus ``overall`` (all CLOSED rows).
  ``stop_loss_count`` counts exit reasons normalized to
  ``"stop loss"`` and ``reversal_count`` those normalized to
  ``"strategy reversal"`` / ``"reversal"`` (the runner's literal
  reason strings, with ``_``/``-`` variants accepted).
  ``friction_share_of_gross_abs`` is ``total_fees`` divided by the
  sum of per-trade absolute gross PnL (``|pnl + fee|``), or ``None``
  when that magnitude is zero.
* **Timeframe volatility profile** — per symbol present in
  ``market_candles`` and per requested timeframe: average ATR
  (simple mean of per-bar ATR(period), mirroring
  :func:`app.strategy.indicators.calculate_atr`) and ATR as a
  percent of close, the configured round-trip cost percent derived
  from ``paper_fee_rate`` / ``paper_slippage_bps`` settings
  (``fee_rate * 2 * 100 + slippage_bps * 2 / 100``), their ratio, and
  the estimated bars needed for one average ATR move to cover that
  cost. Rows stored at the exact timeframe are used when present;
  otherwise ``1m`` rows are resampled into complete target buckets
  (``open=first, high=max, low=min, close=last, volume=sum``), the
  same aggregation as :mod:`app.analysis.timeframe_sensitivity`.
* **Symbol/side matrix** — CLOSED trades grouped by ``(symbol, side)``.
* **Executive takeaways** — deterministic findings derived directly
  from the computed metrics above.

All numeric output is sanitized (``NaN``/``-inf`` -> ``None``,
``+inf`` -> ``"inf"``) so ``json.dumps(..., allow_nan=False)``
always succeeds.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from app.config.settings import (
    DEFAULT_PAPER_FEE_RATE,
    DEFAULT_PAPER_SLIPPAGE_BPS,
    parse_timeframe,
)

__all__ = [
    "DEFAULT_PHASE_BOUNDARY_TIME",
    "build_timeframe_comparison_from_db",
    "format_timeframe_comparison_markdown",
    "main",
]

DEFAULT_PHASE_BOUNDARY_TIME = "2026-12-15T17:40:00+00:00"
_DEFAULT_TIMEFRAMES: tuple[str, ...] = ("1m", "5m", "15m")
_TF_MINUTES_RE = re.compile(r"^(\d+)(m|h|d)$")


def _read_only_uri(db_path: Path) -> str:
    """Build a SQLite ``mode=ro`` URI with percent-encoded specials."""
    abs_path = db_path.resolve()
    posix_path = abs_path.as_posix()
    if posix_path.startswith("//?/"):
        posix_path = posix_path[4:]
    quoted = quote(posix_path, safe="/:")
    return f"file:{quoted}?mode=ro"


def _json_safe(value: Any) -> Any:
    """Recursively convert a value to strict-JSON-safe data."""
    if is_dataclass(value) and not isinstance(value, type):
        return _json_safe(asdict(value))
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(item) for item in value]
    if isinstance(value, float):
        if math.isnan(value) or value == -math.inf:
            return None
        if value == math.inf:
            return "inf"
        return value
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    return str(value)


def _parse_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp; naive values are assumed UTC.

    Accepts a trailing ``Z`` and native ``datetime`` instances.
    """
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _parse_boundary(value: Any) -> datetime:
    parsed = _parse_timestamp(value)
    if parsed is None:
        if isinstance(value, str) and value.strip():
            raise ValueError(
                f"phase_boundary_time is not a valid ISO-8601 timestamp: {value!r}"
            )
        raise ValueError(
            "phase_boundary_time must be a non-empty ISO-8601 string"
        )
    return parsed


def _validate_timeframes(value: Any) -> list[str]:
    if isinstance(value, (str, bytes)) or value is None:
        raise ValueError("timeframes must be a non-empty sequence of timeframes")
    try:
        items = list(value)
    except TypeError:
        raise ValueError(
            "timeframes must be a non-empty sequence of timeframes"
        ) from None
    if not items:
        raise ValueError("timeframes must be a non-empty sequence of timeframes")
    canonical: list[str] = []
    for item in items:
        parsed = parse_timeframe(item)  # ValueError for invalid/non-string
        if parsed not in canonical:
            canonical.append(parsed)
    return canonical


def _validate_initial_equity(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError("initial_equity must be a positive finite number")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("initial_equity must be a positive finite number") from None
    if not math.isfinite(number) or number <= 0.0:
        raise ValueError("initial_equity must be a positive finite number")
    return number


def _validate_atr_period(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("atr_period must be a positive integer")
    return int(value)


def _to_float(value: Any) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _normalize_label(value: Any) -> str:
    text = str(value or "").strip().upper()
    return text or "unknown"


def _hold_seconds(record: dict[str, Any]) -> float | None:
    entry = _parse_timestamp(record.get("entry_time"))
    exit_ = _parse_timestamp(record.get("exit_time"))
    if entry is None or exit_ is None:
        return None
    seconds = (exit_ - entry).total_seconds()
    return seconds if seconds >= 0.0 else None


def _normalize_reason(value: Any) -> str:
    text = str(value or "").strip().lower()
    text = re.sub(r"[_-]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _read_tables(db_path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read CLOSED journal rows and candle rows in one RO connection."""
    conn = sqlite3.connect(_read_only_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        journal: list[dict[str, Any]] = []
        if "trade_journal" in tables:
            journal = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM trade_journal WHERE status = 'CLOSED'"
                ).fetchall()
            ]
        candles: list[dict[str, Any]] = []
        if "market_candles" in tables:
            candles = [
                dict(row)
                for row in conn.execute("SELECT * FROM market_candles").fetchall()
            ]
        return journal, candles
    finally:
        conn.close()


def _zero_phase_bucket() -> dict[str, Any]:
    return {
        "trades": 0,
        "wins": 0,
        "losses": 0,
        "win_rate": 0.0,
        "net_pnl": 0.0,
        "total_fees": 0.0,
        "gross_pnl": 0.0,
        "avg_pnl": 0.0,
        "avg_fee": 0.0,
        "avg_hold_seconds": None,
        "stop_loss_count": 0,
        "reversal_count": 0,
        "friction_share_of_gross_abs": None,
    }


def _summarize_phase(records: list[dict[str, Any]]) -> dict[str, Any]:
    bucket = _zero_phase_bucket()
    net_pnl = 0.0
    total_fees = 0.0
    gross_abs = 0.0
    hold_total = 0.0
    hold_count = 0
    for record in records:
        pnl = _to_float(record.get("pnl"))
        fee = _to_float(record.get("fee"))
        bucket["trades"] += 1
        if pnl > 0.0:
            bucket["wins"] += 1
        else:
            bucket["losses"] += 1
        net_pnl += pnl
        total_fees += fee
        gross_abs += abs(pnl + fee)
        hold = _hold_seconds(record)
        if hold is not None:
            hold_total += hold
            hold_count += 1
        reason = _normalize_reason(record.get("exit_reason"))
        if reason == "stop loss":
            bucket["stop_loss_count"] += 1
        elif reason in ("strategy reversal", "reversal"):
            bucket["reversal_count"] += 1
    count = int(bucket["trades"])
    bucket["win_rate"] = (float(bucket["wins"]) / count) if count else 0.0
    bucket["net_pnl"] = net_pnl
    bucket["total_fees"] = total_fees
    bucket["gross_pnl"] = net_pnl + total_fees
    bucket["avg_pnl"] = (net_pnl / count) if count else 0.0
    bucket["avg_fee"] = (total_fees / count) if count else 0.0
    bucket["avg_hold_seconds"] = (hold_total / hold_count) if hold_count else None
    bucket["friction_share_of_gross_abs"] = (
        (total_fees / gross_abs) if gross_abs > 0.0 else None
    )
    return bucket


def _tf_minutes(timeframe: str) -> int:
    match = _TF_MINUTES_RE.match(timeframe)
    if match is None:  # pragma: no cover - parse_timeframe already gates this
        raise ValueError(f"unsupported timeframe {timeframe!r}")
    value = int(match.group(1))
    unit = match.group(2)
    if unit == "h":
        return value * 60
    if unit == "d":
        return value * 1440
    return value


def _clean_candle_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep finite, well-formed OHLC rows sorted by parsed timestamp."""
    cleaned: list[dict[str, Any]] = []
    for row in rows:
        open_ = _finite_float(row.get("open"))
        high = _finite_float(row.get("high"))
        low = _finite_float(row.get("low"))
        close = _finite_float(row.get("close"))
        if open_ is None or high is None or low is None or close is None:
            continue
        if close <= 0.0 or high < low:
            continue
        volume = _finite_float(row.get("volume"))
        cleaned.append(
            {
                "timestamp": _parse_timestamp(row.get("timestamp")),
                "timestamp_raw": row.get("timestamp"),
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
                "volume": volume if volume is not None else 0.0,
            }
        )
    cleaned.sort(
        key=lambda r: (
            r["timestamp"] is None,
            r["timestamp"].timestamp() if r["timestamp"] is not None else 0.0,
            str(r["timestamp_raw"] or ""),
        )
    )
    return cleaned


def _resample_1m(rows: list[dict[str, Any]], timeframe: str) -> list[dict[str, Any]]:
    """Aggregate 1m rows into complete target-timeframe buckets."""
    minutes = _tf_minutes(timeframe)
    if minutes <= 1:
        return list(rows)
    width_seconds = minutes * 60
    buckets: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        if row["timestamp"] is None:
            continue
        epoch = int(row["timestamp"].timestamp())
        bucket_start = epoch - (epoch % width_seconds)
        buckets.setdefault(bucket_start, []).append(row)
    resampled: list[dict[str, Any]] = []
    for bucket_start in sorted(buckets):
        members = buckets[bucket_start]
        if len(members) != minutes:
            continue  # incomplete bucket
        resampled.append(
            {
                "timestamp": datetime.fromtimestamp(bucket_start, tz=timezone.utc),
                "timestamp_raw": None,
                "open": members[0]["open"],
                "high": max(m["high"] for m in members),
                "low": min(m["low"] for m in members),
                "close": members[-1]["close"],
                "volume": sum(m["volume"] for m in members),
            }
        )
    return resampled


def _atr_stats(rows: list[dict[str, Any]], period: int) -> tuple[float | None, float | None]:
    """Mean ATR and mean ATR-as-%-of-close over warmed-up bars."""
    if len(rows) < period + 1:
        return None, None
    true_ranges: dict[int, float] = {}
    for index in range(1, len(rows)):
        high = rows[index]["high"]
        low = rows[index]["low"]
        prev_close = rows[index - 1]["close"]
        true_ranges[index] = max(
            high - low, abs(high - prev_close), abs(low - prev_close)
        )
    atr_values: list[float] = []
    atr_pcts: list[float] = []
    for index in range(period, len(rows)):
        window = [true_ranges[i] for i in range(index - period + 1, index + 1)]
        if len(window) != period:
            continue
        atr = sum(window) / period
        atr_values.append(atr)
        atr_pcts.append(atr / rows[index]["close"] * 100.0)
    if not atr_values:
        return None, None
    return (
        sum(atr_values) / len(atr_values),
        sum(atr_pcts) / len(atr_pcts),
    )


def _configured_cost_pct() -> tuple[float, float, float]:
    """(fee_rate, slippage_bps, round-trip cost pct) from settings/defaults."""
    paper_fee_rate = DEFAULT_PAPER_FEE_RATE
    paper_slippage_bps = DEFAULT_PAPER_SLIPPAGE_BPS
    try:
        from app.config.settings import settings as _settings

        candidate_fee = _finite_float(getattr(_settings, "paper_fee_rate", None))
        if candidate_fee is not None and candidate_fee >= 0.0:
            paper_fee_rate = candidate_fee
        candidate_slip = _finite_float(
            getattr(_settings, "paper_slippage_bps", None)
        )
        if candidate_slip is not None and candidate_slip >= 0.0:
            paper_slippage_bps = candidate_slip
    except Exception:  # pragma: no cover - settings always importable here
        pass
    cost_pct = float(paper_fee_rate) * 2 * 100 + float(paper_slippage_bps) * 2 / 100
    return float(paper_fee_rate), float(paper_slippage_bps), float(cost_pct)


def _build_volatility_profile(
    candle_rows: list[dict[str, Any]],
    timeframes: list[str],
    atr_period: int,
    cost_pct: float,
) -> dict[str, Any]:
    by_symbol_tf: dict[tuple[str, str], list[dict[str, Any]]] = {}
    symbols: set[str] = set()
    for row in candle_rows:
        symbol = str(row.get("symbol") or "").strip().upper()
        timeframe = str(row.get("timeframe") or "").strip().lower()
        if not symbol or not timeframe:
            continue
        symbols.add(symbol)
        by_symbol_tf.setdefault((symbol, timeframe), []).append(row)

    profile: dict[str, Any] = {}
    for symbol in sorted(symbols):
        per_tf: dict[str, Any] = {}
        source_1m: list[dict[str, Any]] | None = None
        for timeframe in timeframes:
            exact = by_symbol_tf.get((symbol, timeframe))
            if exact:
                series = _clean_candle_rows(exact)
            elif timeframe != "1m":
                if source_1m is None:
                    source_1m = _clean_candle_rows(
                        by_symbol_tf.get((symbol, "1m"), [])
                    )
                series = _resample_1m(source_1m, timeframe) if source_1m else []
            else:
                series = []
            avg_atr, avg_atr_pct = _atr_stats(series, atr_period)
            ratio = (
                (avg_atr_pct / cost_pct)
                if (avg_atr_pct is not None and cost_pct > 0.0)
                else None
            )
            bars_to_cover = (
                (cost_pct / avg_atr_pct)
                if (avg_atr_pct is not None and avg_atr_pct > 0.0)
                else None
            )
            per_tf[timeframe] = {
                "symbol": symbol,
                "timeframe": timeframe,
                "bars": len(series),
                "avg_atr": avg_atr,
                "avg_atr_pct": avg_atr_pct,
                "configured_round_trip_cost_pct": cost_pct,
                "atr_to_cost_ratio": ratio,
                "estimated_bars_to_cover_cost": bars_to_cover,
            }
        profile[symbol] = per_tf
    return profile


def _build_symbol_side_matrix(
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    accumulators: dict[tuple[str, str], dict[str, Any]] = {}
    for record in records:
        symbol = _normalize_label(record.get("symbol"))
        side = _normalize_label(record.get("side"))
        key = (symbol, side)
        bucket = accumulators.setdefault(
            key,
            {
                "symbol": symbol,
                "side": side,
                "trades": 0,
                "wins": 0,
                "losses": 0,
                "net_pnl": 0.0,
                "total_fees": 0.0,
            },
        )
        pnl = _to_float(record.get("pnl"))
        fee = _to_float(record.get("fee"))
        bucket["trades"] += 1
        if pnl > 0.0:
            bucket["wins"] += 1
        else:
            bucket["losses"] += 1
        bucket["net_pnl"] += pnl
        bucket["total_fees"] += fee

    matrix: dict[str, Any] = {}
    for (symbol, side), bucket in sorted(accumulators.items()):
        count = int(bucket["trades"])
        matrix.setdefault(symbol, {})[side] = {
            "symbol": symbol,
            "side": side,
            "trades": count,
            "wins": int(bucket["wins"]),
            "losses": int(bucket["losses"]),
            "win_rate": (float(bucket["wins"]) / count) if count else 0.0,
            "net_pnl": float(bucket["net_pnl"]),
            "gross_pnl": float(bucket["net_pnl"]) + float(bucket["total_fees"]),
            "total_fees": float(bucket["total_fees"]),
            "avg_pnl": (float(bucket["net_pnl"]) / count) if count else 0.0,
        }
    return matrix


def _build_takeaways(
    *,
    phase_comparison: dict[str, Any],
    volatility_profile: dict[str, Any],
    symbol_side_matrix: dict[str, Any],
) -> list[str]:
    takeaways: list[str] = []
    overall = phase_comparison.get("overall") or {}
    pre = phase_comparison.get("pre_boundary") or {}
    post = phase_comparison.get("post_boundary") or {}
    total_trades = int(overall.get("trades") or 0)

    if total_trades == 0:
        takeaways.append(
            "No closed trades found in trade_journal; "
            "soak-phase comparison is empty."
        )
    else:
        if int(pre.get("trades") or 0) > 0 and int(post.get("trades") or 0) > 0:
            pre_rate = float(pre.get("win_rate") or 0.0)
            post_rate = float(post.get("win_rate") or 0.0)
            direction = (
                "higher"
                if post_rate > pre_rate
                else "lower"
                if post_rate < pre_rate
                else "unchanged"
            )
            takeaways.append(
                f"Post-boundary win rate {post_rate:.4f} is {direction} "
                f"than pre-boundary {pre_rate:.4f} "
                f"(post net PnL {float(post.get('net_pnl') or 0.0):.2f} "
                f"vs pre {float(pre.get('net_pnl') or 0.0):.2f})."
            )
        friction_share = overall.get("friction_share_of_gross_abs")
        if isinstance(friction_share, (int, float)) and not isinstance(
            friction_share, bool
        ):
            takeaways.append(
                f"Overall friction share of gross magnitude is "
                f"{float(friction_share):.4f} "
                f"(fees {float(overall.get('total_fees') or 0.0):.2f})."
            )
        stop_count = int(overall.get("stop_loss_count") or 0)
        if stop_count > 0:
            takeaways.append(
                f"Stop-loss exits account for {stop_count} of "
                f"{total_trades} closed trades "
                f"({stop_count / total_trades:.4f})."
            )

    # One volatility/cost line per timeframe (first symbol, sorted,
    # that has a computable ATR/cost relationship), in request order.
    seen_timeframes: list[str] = []
    for per_tf in volatility_profile.values():
        for timeframe in per_tf:
            if timeframe not in seen_timeframes:
                seen_timeframes.append(timeframe)
    for timeframe in seen_timeframes:
        for symbol in sorted(volatility_profile):
            entry = (volatility_profile.get(symbol) or {}).get(timeframe) or {}
            bars_to_cover = entry.get("estimated_bars_to_cover_cost")
            ratio = entry.get("atr_to_cost_ratio")
            if isinstance(bars_to_cover, (int, float)) and isinstance(
                ratio, (int, float)
            ):
                takeaways.append(
                    f"{symbol} {timeframe} volatility covers round-trip "
                    f"cost in ~{float(bars_to_cover):.2f} bars "
                    f"(ATR/cost {float(ratio):.2f}x)."
                )
                break

    cells: list[dict[str, Any]] = []
    for symbol in sorted(symbol_side_matrix):
        for side in sorted(symbol_side_matrix[symbol]):
            cells.append(symbol_side_matrix[symbol][side])
    if cells:
        strongest = max(
            cells, key=lambda c: (float(c.get("net_pnl") or 0.0),)
        )
        # Deterministic tie-break: lexicographically first cell among
        # those sharing the extreme net PnL.
        extreme = float(strongest.get("net_pnl") or 0.0)
        strongest = sorted(
            (c for c in cells if float(c.get("net_pnl") or 0.0) == extreme),
            key=lambda c: (str(c.get("symbol")), str(c.get("side"))),
        )[0]
        takeaways.append(
            f"Strongest (symbol, side) cell: {strongest.get('symbol')} "
            f"{strongest.get('side')} net "
            f"{float(strongest.get('net_pnl') or 0.0):.2f} over "
            f"{int(strongest.get('trades') or 0)} trades."
        )
        weakest_extreme = min(float(c.get("net_pnl") or 0.0) for c in cells)
        weakest = sorted(
            (
                c
                for c in cells
                if float(c.get("net_pnl") or 0.0) == weakest_extreme
            ),
            key=lambda c: (str(c.get("symbol")), str(c.get("side"))),
        )[0]
        if (weakest.get("symbol"), weakest.get("side")) != (
            strongest.get("symbol"),
            strongest.get("side"),
        ):
            takeaways.append(
                f"Weakest (symbol, side) cell: {weakest.get('symbol')} "
                f"{weakest.get('side')} net "
                f"{float(weakest.get('net_pnl') or 0.0):.2f} over "
                f"{int(weakest.get('trades') or 0)} trades."
            )

    if not volatility_profile:
        takeaways.append(
            "No market_candles rows found; volatility profile unavailable."
        )
    return takeaways


def build_timeframe_comparison_from_db(
    db_path: str | Path = "data/atlas.db",
    phase_boundary_time: str = DEFAULT_PHASE_BOUNDARY_TIME,
    timeframes: tuple[str, ...] = _DEFAULT_TIMEFRAMES,
    initial_equity: float = 10_000.0,
    atr_period: int = 14,
) -> dict[str, Any]:
    """Build the read-only timeframe/soak-phase comparative payload.

    Raises ``FileNotFoundError`` for a missing database and
    ``ValueError`` for an invalid boundary, empty/invalid
    timeframes, non-positive/non-finite ``initial_equity``, or
    ``atr_period <= 0``. Missing tables or empty rows yield
    deterministic zeroed/empty structures instead of crashing.
    """
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Database not found: {path}")
    boundary = _parse_boundary(phase_boundary_time)
    canonical_timeframes = _validate_timeframes(timeframes)
    start_equity = _validate_initial_equity(initial_equity)
    period = _validate_atr_period(atr_period)

    journal, candles = _read_tables(path)

    pre_records: list[dict[str, Any]] = []
    post_records: list[dict[str, Any]] = []
    for record in journal:
        exit_dt = _parse_timestamp(record.get("exit_time"))
        if exit_dt is None:
            continue  # counted in overall only
        if exit_dt < boundary:
            pre_records.append(record)
        else:
            post_records.append(record)

    phase_comparison = {
        "pre_boundary": _summarize_phase(pre_records),
        "post_boundary": _summarize_phase(post_records),
        "overall": _summarize_phase(journal),
    }

    fee_rate, slippage_bps, cost_pct = _configured_cost_pct()
    volatility_profile = _build_volatility_profile(
        candles, canonical_timeframes, period, cost_pct
    )
    symbol_side_matrix = _build_symbol_side_matrix(journal)
    takeaways = _build_takeaways(
        phase_comparison=phase_comparison,
        volatility_profile=volatility_profile,
        symbol_side_matrix=symbol_side_matrix,
    )

    payload: dict[str, Any] = {
        "db_path": str(db_path),
        "phase_boundary_time": str(phase_boundary_time),
        "timeframes": canonical_timeframes,
        "initial_equity": start_equity,
        "atr_period": period,
        "paper_fee_rate": fee_rate,
        "paper_slippage_bps": slippage_bps,
        "configured_round_trip_cost_pct": cost_pct,
        "phase_comparison": phase_comparison,
        "timeframe_volatility_profile": volatility_profile,
        "symbol_side_matrix": symbol_side_matrix,
        "executive_takeaways": takeaways,
    }
    return _json_safe(payload)


def _fmt_money(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            return "n/a"
        return f"{float(value):.2f}"
    if value == "inf":
        return "inf"
    return "n/a"


def _fmt_ratio(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            return "n/a"
        return f"{float(value):.4f}"
    if value == "inf":
        return "inf"
    return "n/a"


def _fmt_optional(value: Any) -> str:
    if value is None:
        return "n/a"
    return _fmt_ratio(value)


def format_timeframe_comparison_markdown(
    payload: dict[str, Any],
    *,
    db_path: str | Path = "data/atlas.db",
) -> str:
    """Format a timeframe-comparison payload as a Markdown report."""
    phase = payload.get("phase_comparison") or {}
    lines = [
        "# ATLAS Multi-Timeframe & Soak-Phase Comparison",
        "",
        f"Database: `{db_path}` (read-only)"
        f" | phase_boundary_time: `{payload.get('phase_boundary_time')}`"
        f" | timeframes: {', '.join(payload.get('timeframes') or [])}"
        f" | initial_equity: {_fmt_money(payload.get('initial_equity'))}"
        f" | atr_period: {payload.get('atr_period')}"
        f" | configured_round_trip_cost_pct: {_fmt_ratio(payload.get('configured_round_trip_cost_pct'))}",
        "",
        "> Read-only comparative diagnostics. No orders are issued and "
        "the source database was not modified.",
        "",
        "## Executive Takeaways",
        "",
    ]
    takeaways = payload.get("executive_takeaways") or []
    if takeaways:
        lines.extend(f"- {item}" for item in takeaways)
    else:
        lines.append("- No findings available.")

    lines.extend(
        [
            "",
            "## Phase Comparison",
            "",
            "| Bucket | Trades | Wins | Losses | Win rate | Net PnL | Fees | Gross PnL | Avg PnL | Avg fee | Avg hold (s) | Stop-loss | Reversal | Friction share |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for key in ("pre_boundary", "post_boundary", "overall"):
        bucket = phase.get(key) or {}
        lines.append(
            "| {key} | {trades} | {wins} | {losses} | {win_rate:.4f} | "
            "{net} | {fees} | {gross} | {avg} | {avg_fee} | {hold} | "
            "{stops} | {reversals} | {share} |".format(
                key=key,
                trades=bucket.get("trades", 0),
                wins=bucket.get("wins", 0),
                losses=bucket.get("losses", 0),
                win_rate=float(bucket.get("win_rate") or 0.0),
                net=_fmt_money(bucket.get("net_pnl")),
                fees=_fmt_money(bucket.get("total_fees")),
                gross=_fmt_money(bucket.get("gross_pnl")),
                avg=_fmt_money(bucket.get("avg_pnl")),
                avg_fee=_fmt_money(bucket.get("avg_fee")),
                hold=_fmt_optional(bucket.get("avg_hold_seconds")),
                stops=bucket.get("stop_loss_count", 0),
                reversals=bucket.get("reversal_count", 0),
                share=_fmt_optional(bucket.get("friction_share_of_gross_abs")),
            )
        )

    lines.extend(
        [
            "",
            "## Timeframe Volatility Profile",
            "",
            "| Symbol | Timeframe | Bars | Avg ATR | Avg ATR % | Round-trip cost % | ATR/cost | Est. bars to cover cost |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    profile = payload.get("timeframe_volatility_profile") or {}
    if profile:
        for symbol in sorted(profile):
            for timeframe in payload.get("timeframes") or sorted(
                (profile.get(symbol) or {}).keys()
            ):
                entry = (profile.get(symbol) or {}).get(timeframe)
                if entry is None:
                    continue
                lines.append(
                    "| {symbol} | {tf} | {bars} | {atr} | {atr_pct} | "
                    "{cost} | {ratio} | {bars_cover} |".format(
                        symbol=symbol,
                        tf=timeframe,
                        bars=entry.get("bars", 0),
                        atr=_fmt_optional(entry.get("avg_atr")),
                        atr_pct=_fmt_optional(entry.get("avg_atr_pct")),
                        cost=_fmt_ratio(
                            entry.get("configured_round_trip_cost_pct")
                        ),
                        ratio=_fmt_optional(entry.get("atr_to_cost_ratio")),
                        bars_cover=_fmt_optional(
                            entry.get("estimated_bars_to_cover_cost")
                        ),
                    )
                )
    else:
        lines.append("| (none) |  | 0 | n/a | n/a | n/a | n/a | n/a |")

    lines.extend(
        [
            "",
            "## Symbol / Side Matrix",
            "",
            "| Symbol | Side | Trades | Wins | Losses | Win rate | Net PnL | Gross PnL | Fees | Avg PnL |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    matrix = payload.get("symbol_side_matrix") or {}
    if matrix:
        for symbol in sorted(matrix):
            for side in sorted(matrix[symbol]):
                cell = matrix[symbol][side]
                lines.append(
                    "| {symbol} | {side} | {trades} | {wins} | {losses} | "
                    "{win_rate:.4f} | {net} | {gross} | {fees} | {avg} |".format(
                        symbol=symbol,
                        side=side,
                        trades=cell.get("trades", 0),
                        wins=cell.get("wins", 0),
                        losses=cell.get("losses", 0),
                        win_rate=float(cell.get("win_rate") or 0.0),
                        net=_fmt_money(cell.get("net_pnl")),
                        gross=_fmt_money(cell.get("gross_pnl")),
                        fees=_fmt_money(cell.get("total_fees")),
                        avg=_fmt_money(cell.get("avg_pnl")),
                    )
                )
    else:
        lines.append(
            "| (none) |  | 0 | 0 | 0 | 0.0000 | 0.00 | 0.00 | 0.00 | 0.00 |"
        )
    lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _parse_cli_timeframes(raw: str) -> tuple[str, ...]:
    labels = tuple(t.strip() for t in raw.split(",") if t.strip())
    if not labels:
        raise ValueError("--timeframes must specify at least one timeframe")
    return labels


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.timeframe_comparison",
        description=(
            "Read-only multi-timeframe volatility and soak-phase "
            "comparison over ATLAS journal trades and candles."
        ),
    )
    parser.add_argument(
        "--db",
        default="data/atlas.db",
        help="Path to the ATLAS SQLite database (read-only; default: data/atlas.db).",
    )
    parser.add_argument(
        "--boundary",
        default=DEFAULT_PHASE_BOUNDARY_TIME,
        help=(
            "ISO-8601 phase boundary; trades exiting at/after it are "
            f"post-boundary (default: {DEFAULT_PHASE_BOUNDARY_TIME})."
        ),
    )
    parser.add_argument(
        "--timeframes",
        default=",".join(_DEFAULT_TIMEFRAMES),
        help="Comma-separated timeframes (default: 1m,5m,15m).",
    )
    parser.add_argument(
        "--initial-equity",
        type=float,
        default=10_000.0,
        help="Initial equity metadata (default: 10000).",
    )
    parser.add_argument(
        "--atr-period",
        type=int,
        default=14,
        help="ATR period for the volatility profile (default: 14).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print deterministic JSON instead of Markdown.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint. Returns a process exit code."""
    args = _build_parser().parse_args(argv)
    payload = build_timeframe_comparison_from_db(
        db_path=args.db,
        phase_boundary_time=args.boundary,
        timeframes=_parse_cli_timeframes(args.timeframes),
        initial_equity=args.initial_equity,
        atr_period=args.atr_period,
    )
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(
            format_timeframe_comparison_markdown(payload, db_path=args.db),
            end="",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
