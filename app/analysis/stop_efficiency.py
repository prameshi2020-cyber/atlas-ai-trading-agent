"""Standalone, strictly read-only Stop-Loss Efficiency Analyzer.

Opens the SQLite database exclusively in read-only URI mode
(``file:...?mode=ro``, ``uri=True``) — the convention shared by
:mod:`app.analysis.timeframe_comparison`,
:mod:`app.analysis.symbol_breakdown`, and
:mod:`app.analysis.trade_excursion` — so the source database is
never modified and no ``-wal``/``-shm``/``-journal`` sidecars are
created.

For CLOSED ``trade_journal`` rows (optionally filtered to
``exit_time >= since_exit_time``) it answers four operator questions
about stop-loss exits (exit reasons normalized to ``"stop loss"``,
accepting the runner's ``"stop loss"`` and ``"stop_loss"`` forms):

* How much do stop-outs cost (summary PnL/fees/holds)?
* Were the stops premature — did price recover to entry within the
  next ``lookahead_bars`` candles on the requested timeframe
  (exact-timeframe rows preferred; complete-bucket ``1m`` resampling
  as the fallback, as in ``timeframe_comparison``)?
* Did realized stop losses stay inside the configured risk budget
  (``reference_equity * risk_budget_pct`` per stop)?
* Would wider ATR-multiple stops have survived? Each stop trade with
  a computable entry-bar ATR is replayed against hypothetical stops
  at ``entry_price -/+ multiplier * entry_ATR`` over the candle path
  from entry through the lookahead window (bars strictly after the
  entry bar).

All numeric output is sanitized (``NaN``/``-inf`` -> ``None``,
``+inf`` -> ``"inf"``) so ``json.dumps(..., allow_nan=False)``
always succeeds.
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import re
import sqlite3
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from app.config.settings import parse_timeframe

__all__ = [
    "build_stop_efficiency_from_db",
    "format_stop_efficiency_markdown",
    "main",
]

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
    """Parse an ISO-8601 timestamp; naive values are assumed UTC."""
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


def _parse_since(since_exit_time: str | None) -> datetime | None:
    if since_exit_time is None:
        return None
    parsed = _parse_timestamp(since_exit_time)
    if parsed is None:
        raise ValueError(
            f"since_exit_time is not a valid ISO-8601 timestamp: "
            f"{since_exit_time!r}"
        )
    return parsed


def _validate_positive_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return int(value)


def _validate_positive_float(name: str, value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive finite number")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a positive finite number") from None
    if not math.isfinite(number) or number <= 0.0:
        raise ValueError(f"{name} must be a positive finite number")
    return number


def _validate_multipliers(value: Any) -> list[float]:
    if isinstance(value, (str, bytes)) or value is None:
        raise ValueError(
            "atr_multipliers must be a non-empty sequence of positive numbers"
        )
    try:
        items = list(value)
    except TypeError:
        raise ValueError(
            "atr_multipliers must be a non-empty sequence of positive numbers"
        ) from None
    if not items:
        raise ValueError(
            "atr_multipliers must be a non-empty sequence of positive numbers"
        )
    multipliers: list[float] = []
    for item in items:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ValueError(
                "atr_multipliers must contain only positive finite numbers"
            )
        number = float(item)
        if not math.isfinite(number) or number <= 0.0:
            raise ValueError(
                "atr_multipliers must contain only positive finite numbers"
            )
        if number not in multipliers:
            multipliers.append(number)
    return multipliers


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


def _is_stop_loss(record: dict[str, Any]) -> bool:
    text = str(record.get("exit_reason") or "").strip().lower()
    text = re.sub(r"[_-]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text == "stop loss"


def _hold_seconds(record: dict[str, Any]) -> float | None:
    entry = _parse_timestamp(record.get("entry_time"))
    exit_ = _parse_timestamp(record.get("exit_time"))
    if entry is None or exit_ is None:
        return None
    seconds = (exit_ - entry).total_seconds()
    return seconds if seconds >= 0.0 else None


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
    """Keep finite, well-formed, timestamped OHLC rows sorted by time."""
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
        timestamp = _parse_timestamp(row.get("timestamp"))
        if timestamp is None:
            continue
        volume = _finite_float(row.get("volume"))
        cleaned.append(
            {
                "timestamp": timestamp,
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
                "volume": volume if volume is not None else 0.0,
            }
        )
    cleaned.sort(key=lambda r: r["timestamp"])
    return cleaned


def _resample_1m(rows: list[dict[str, Any]], timeframe: str) -> list[dict[str, Any]]:
    """Aggregate 1m rows into complete target-timeframe buckets."""
    minutes = _tf_minutes(timeframe)
    if minutes <= 1:
        return list(rows)
    width_seconds = minutes * 60
    buckets: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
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
                "open": members[0]["open"],
                "high": max(m["high"] for m in members),
                "low": min(m["low"] for m in members),
                "close": members[-1]["close"],
                "volume": sum(m["volume"] for m in members),
            }
        )
    return resampled


def _build_series_by_symbol(
    candle_rows: list[dict[str, Any]], timeframe: str
) -> dict[str, list[dict[str, Any]]]:
    """Per-symbol cleaned series for ``timeframe`` (exact rows preferred,
    complete-bucket 1m resampling as fallback when exact rows absent)."""
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    symbols: set[str] = set()
    for row in candle_rows:
        symbol = str(row.get("symbol") or "").strip().upper()
        tf = str(row.get("timeframe") or "").strip().lower()
        if not symbol or not tf:
            continue
        symbols.add(symbol)
        grouped.setdefault((symbol, tf), []).append(row)

    series_by_symbol: dict[str, list[dict[str, Any]]] = {}
    for symbol in symbols:
        exact = grouped.get((symbol, timeframe))
        if exact:
            series_by_symbol[symbol] = _clean_candle_rows(exact)
        elif timeframe != "1m":
            source = _clean_candle_rows(grouped.get((symbol, "1m"), []))
            series_by_symbol[symbol] = (
                _resample_1m(source, timeframe) if source else []
            )
        else:
            series_by_symbol[symbol] = []
    return series_by_symbol


def _atr_series(rows: list[dict[str, Any]], period: int) -> list[float | None]:
    """Per-bar ATR(period): SMA of the last ``period`` true ranges.

    Mirrors :func:`app.strategy.indicators.calculate_atr` evaluated at
    each bar; ``None`` until ``period`` true ranges are available.
    """
    result: list[float | None] = [None] * len(rows)
    true_ranges: dict[int, float] = {}
    for index in range(1, len(rows)):
        high = rows[index]["high"]
        low = rows[index]["low"]
        prev_close = rows[index - 1]["close"]
        true_ranges[index] = max(
            high - low, abs(high - prev_close), abs(low - prev_close)
        )
    for index in range(period, len(rows)):
        window = [true_ranges[i] for i in range(index - period + 1, index + 1)]
        if len(window) == period:
            result[index] = sum(window) / period
    return result


def _post_exit_window(
    series: list[dict[str, Any]], exit_dt: datetime, lookahead_bars: int
) -> list[dict[str, Any]]:
    """First ``lookahead_bars`` bars strictly after ``exit_dt``."""
    timestamps = [row["timestamp"] for row in series]
    start = bisect.bisect_right(timestamps, exit_dt)
    return series[start : start + lookahead_bars]


def _favorable_pct(record: dict[str, Any], window: list[dict[str, Any]]) -> float | None:
    """Max favorable move % from exit_price over the lookahead window."""
    exit_price = _finite_float(record.get("exit_price"))
    if exit_price is None or exit_price <= 0.0 or not window:
        return None
    side = _normalize_label(record.get("side"))
    if side == "SHORT":
        best = min(row["low"] for row in window)
        return (exit_price - best) / exit_price * 100.0
    best = max(row["high"] for row in window)
    return (best - exit_price) / exit_price * 100.0


def _recovered_to_entry(
    record: dict[str, Any], window: list[dict[str, Any]]
) -> bool:
    entry_price = _finite_float(record.get("entry_price"))
    if entry_price is None or entry_price <= 0.0 or not window:
        return False
    side = _normalize_label(record.get("side"))
    if side == "SHORT":
        return min(row["low"] for row in window) <= entry_price
    return max(row["high"] for row in window) >= entry_price


def build_stop_efficiency_from_db(
    db_path: str | Path = "data/atlas.db",
    timeframe: str = "5m",
    lookahead_bars: int = 6,
    atr_period: int = 14,
    atr_multipliers: tuple[float, ...] = (1.5, 2.0, 2.5, 3.0),
    since_exit_time: str | None = None,
    risk_budget_pct: float = 0.01,
    reference_equity: float = 10_000.0,
) -> dict[str, Any]:
    """Build the read-only stop-loss efficiency payload.

    Raises ``FileNotFoundError`` for a missing database and
    ``ValueError`` for invalid timeframe/lookahead/ATR period/
    multipliers/since/risk inputs. Missing tables or empty rows
    yield deterministic zeroed/empty structures.
    """
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Database not found: {path}")
    canonical_tf = parse_timeframe(timeframe)
    lookahead = _validate_positive_int("lookahead_bars", lookahead_bars)
    period = _validate_positive_int("atr_period", atr_period)
    multipliers = _validate_multipliers(atr_multipliers)
    since = _parse_since(since_exit_time)
    budget_pct = _validate_positive_float("risk_budget_pct", risk_budget_pct)
    ref_equity = _validate_positive_float("reference_equity", reference_equity)

    journal, candles = _read_tables(path)

    closed: list[dict[str, Any]] = []
    for record in journal:
        if since is not None:
            exit_dt = _parse_timestamp(record.get("exit_time"))
            if exit_dt is None or exit_dt < since:
                continue
        closed.append(record)

    stops = [record for record in closed if _is_stop_loss(record)]
    series_by_symbol = _build_series_by_symbol(candles, canonical_tf)

    # --- a) stop-loss summary -------------------------------------------------
    stop_net = 0.0
    stop_fees = 0.0
    hold_total = 0.0
    hold_count = 0
    for record in stops:
        stop_net += _to_float(record.get("pnl"))
        stop_fees += _to_float(record.get("fee"))
        hold = _hold_seconds(record)
        if hold is not None:
            hold_total += hold
            hold_count += 1
    stop_summary = {
        "total_closed_trades": len(closed),
        "stop_loss_trades": len(stops),
        "stop_loss_rate": (len(stops) / len(closed)) if closed else 0.0,
        "non_stop_trades": len(closed) - len(stops),
        "total_net_pnl": stop_net,
        "total_fees": stop_fees,
        "total_gross_pnl": stop_net + stop_fees,
        "avg_net_pnl": (stop_net / len(stops)) if stops else 0.0,
        "avg_fee": (stop_fees / len(stops)) if stops else 0.0,
        "avg_hold_seconds": (hold_total / hold_count) if hold_count else None,
    }

    # --- b) premature stop analysis -------------------------------------------
    # Per-stop lookahead windows, reused by (d) and (e).
    stop_windows: dict[int, list[dict[str, Any]]] = {}
    covered_records: list[dict[str, Any]] = []
    premature_count = 0
    favorable_values: list[float] = []
    for record in stops:
        exit_dt = _parse_timestamp(record.get("exit_time"))
        symbol = _normalize_label(record.get("symbol"))
        series = series_by_symbol.get(symbol) or []
        window = (
            _post_exit_window(series, exit_dt, lookahead) if exit_dt is not None else []
        )
        stop_windows[id(record)] = window
        if not window:
            continue
        covered_records.append(record)
        if _recovered_to_entry(record, window):
            premature_count += 1
        favorable = _favorable_pct(record, window)
        if favorable is not None:
            favorable_values.append(favorable)
    covered_count = len(covered_records)
    premature_analysis = {
        "covered_stops": covered_count,
        "uncovered_stops": len(stops) - covered_count,
        "premature_stop_count": premature_count,
        "premature_stop_rate": (
            (premature_count / covered_count) if covered_count else None
        ),
        "avg_post_stop_favorable_pct": (
            (sum(favorable_values) / len(favorable_values))
            if favorable_values
            else None
        ),
    }

    # --- c) risk budget adherence ---------------------------------------------
    budget_amount = ref_equity * budget_pct
    losses = [max(0.0, -_to_float(record.get("pnl"))) for record in stops]
    exceeding = sum(1 for loss in losses if loss > budget_amount)
    avg_loss = (sum(losses) / len(losses)) if losses else None
    risk_budget = {
        "budget_amount": budget_amount,
        "avg_stop_loss_amount": avg_loss,
        "max_stop_loss_amount": max(losses) if losses else None,
        "avg_loss_to_budget_ratio": (
            (avg_loss / budget_amount) if avg_loss is not None else None
        ),
        "stops_exceeding_budget_count": exceeding,
        "stops_exceeding_budget_rate": (
            (exceeding / len(stops)) if stops else 0.0
        ),
    }

    # --- d) ATR multiplier sensitivity -----------------------------------------
    # Eligibility and candle path per stop trade (independent of m).
    evaluated: list[tuple[dict[str, Any], float, list[dict[str, Any]]]] = []
    atr_by_symbol: dict[str, list[float | None]] = {}
    for record in stops:
        entry_dt = _parse_timestamp(record.get("entry_time"))
        exit_dt = _parse_timestamp(record.get("exit_time"))
        entry_price = _finite_float(record.get("entry_price"))
        if entry_dt is None or exit_dt is None or entry_dt > exit_dt:
            continue
        if entry_price is None or entry_price <= 0.0:
            continue
        symbol = _normalize_label(record.get("symbol"))
        series = series_by_symbol.get(symbol) or []
        if not series:
            continue
        window = stop_windows.get(id(record)) or []
        if not window:
            continue  # no coverage through exit + lookahead
        if symbol not in atr_by_symbol:
            atr_by_symbol[symbol] = _atr_series(series, period)
        timestamps = [row["timestamp"] for row in series]
        entry_index = bisect.bisect_right(timestamps, entry_dt) - 1
        if entry_index < 0:
            continue
        # Entry-bar ATR needs the bar at/before entry to be the entry
        # bar itself in time (no bar may sit strictly between it and
        # entry_time by construction of bisect_right).
        entry_atr = atr_by_symbol[symbol][entry_index]
        if entry_atr is None:
            continue
        lookahead_end = window[-1]["timestamp"]
        path = [
            row
            for row in series[entry_index + 1 :]
            if row["timestamp"] <= lookahead_end
        ]
        if not path:
            continue
        evaluated.append((record, float(entry_atr), path))

    sensitivity_rows: list[dict[str, Any]] = []
    for multiplier in multipliers:
        still_stop = 0
        survive = 0
        for record, entry_atr, path in evaluated:
            entry_price = float(record.get("entry_price"))  # type: ignore[arg-type]
            side = _normalize_label(record.get("side"))
            if side == "SHORT":
                hypothetical_stop = entry_price + multiplier * entry_atr
                touched = any(row["high"] >= hypothetical_stop for row in path)
            else:
                hypothetical_stop = entry_price - multiplier * entry_atr
                touched = any(row["low"] <= hypothetical_stop for row in path)
            if touched:
                still_stop += 1
            else:
                survive += 1
        sensitivity_rows.append(
            {
                "multiplier": multiplier,
                "evaluated_trades": len(evaluated),
                "would_still_stop_count": still_stop,
                "would_survive_count": survive,
                "survival_rate": (
                    (survive / len(evaluated)) if evaluated else 0.0
                ),
            }
        )

    # --- e) by-symbol -----------------------------------------------------------
    by_symbol_acc: dict[str, dict[str, Any]] = {}
    covered_ids = {id(record) for record in covered_records}
    premature_ids: set[int] = set()
    for record in covered_records:
        if _recovered_to_entry(record, stop_windows.get(id(record)) or []):
            premature_ids.add(id(record))
    for record in stops:
        symbol = _normalize_label(record.get("symbol"))
        bucket = by_symbol_acc.setdefault(
            symbol,
            {
                "symbol": symbol,
                "stop_loss_trades": 0,
                "total_net_pnl": 0.0,
                "covered_stops": 0,
                "premature_stop_count": 0,
            },
        )
        bucket["stop_loss_trades"] += 1
        bucket["total_net_pnl"] += _to_float(record.get("pnl"))
        if id(record) in covered_ids:
            bucket["covered_stops"] += 1
        if id(record) in premature_ids:
            bucket["premature_stop_count"] += 1
    by_symbol: dict[str, Any] = {}
    for symbol in sorted(by_symbol_acc):
        bucket = by_symbol_acc[symbol]
        count = int(bucket["stop_loss_trades"])
        covered = int(bucket["covered_stops"])
        premature = int(bucket["premature_stop_count"])
        total_net = float(bucket["total_net_pnl"])
        by_symbol[symbol] = {
            "symbol": symbol,
            "stop_loss_trades": count,
            "total_net_pnl": total_net,
            "avg_net_pnl": (total_net / count) if count else 0.0,
            "covered_stops": covered,
            "premature_stop_count": premature,
            "premature_stop_rate": (premature / covered) if covered else None,
        }

    # --- f) executive takeaways --------------------------------------------------
    takeaways = _build_takeaways(
        stop_summary=stop_summary,
        premature_analysis=premature_analysis,
        risk_budget=risk_budget,
        sensitivity_rows=sensitivity_rows,
        lookahead_bars=lookahead,
        timeframe=canonical_tf,
    )

    payload: dict[str, Any] = {
        "db_path": str(db_path),
        "timeframe": canonical_tf,
        "lookahead_bars": lookahead,
        "atr_period": period,
        "atr_multipliers": multipliers,
        "since_exit_time": since_exit_time,
        "risk_budget_pct": budget_pct,
        "reference_equity": ref_equity,
        "stop_loss_summary": stop_summary,
        "premature_stop_analysis": premature_analysis,
        "risk_budget_adherence": risk_budget,
        "atr_multiplier_sensitivity": sensitivity_rows,
        "by_symbol": by_symbol,
        "executive_takeaways": takeaways,
    }
    return _json_safe(payload)


def _build_takeaways(
    *,
    stop_summary: dict[str, Any],
    premature_analysis: dict[str, Any],
    risk_budget: dict[str, Any],
    sensitivity_rows: list[dict[str, Any]],
    lookahead_bars: int,
    timeframe: str,
) -> list[str]:
    takeaways: list[str] = []
    total = int(stop_summary.get("total_closed_trades") or 0)
    stops = int(stop_summary.get("stop_loss_trades") or 0)
    if total == 0:
        return [
            "No closed trades found in trade_journal; "
            "stop-loss efficiency analysis is empty."
        ]
    if stops == 0:
        return [f"No stop-loss exits among {total} closed trades."]

    takeaways.append(
        f"Stop-loss exits account for {stops} of {total} closed trades "
        f"({float(stop_summary.get('stop_loss_rate') or 0.0):.4f}); "
        f"total stop net PnL {float(stop_summary.get('total_net_pnl') or 0.0):.2f} "
        f"including fees {float(stop_summary.get('total_fees') or 0.0):.2f}."
    )

    covered = int(premature_analysis.get("covered_stops") or 0)
    premature = int(premature_analysis.get("premature_stop_count") or 0)
    if covered > 0:
        takeaways.append(
            f"{premature} of {covered} covered stop-outs recovered to "
            f"entry within {lookahead_bars} {timeframe} bars "
            f"(premature-stop rate {premature / covered:.4f})."
        )
    else:
        takeaways.append(
            f"No stop-loss trades have post-exit {timeframe} candle "
            f"coverage; premature-stop check unavailable."
        )

    exceeding = int(risk_budget.get("stops_exceeding_budget_count") or 0)
    takeaways.append(
        f"{exceeding} of {stops} stop-outs exceeded the risk budget of "
        f"{float(risk_budget.get('budget_amount') or 0.0):.2f} per trade."
    )

    if sensitivity_rows and int(sensitivity_rows[0].get("evaluated_trades") or 0) > 0:
        narrow = sensitivity_rows[0]
        wide = sensitivity_rows[-1]
        takeaways.append(
            f"Widening the ATR stop multiplier from "
            f"{float(narrow.get('multiplier') or 0.0):.2f}x to "
            f"{float(wide.get('multiplier') or 0.0):.2f}x raises survival "
            f"from {float(narrow.get('survival_rate') or 0.0):.4f} to "
            f"{float(wide.get('survival_rate') or 0.0):.4f} among "
            f"{int(narrow.get('evaluated_trades') or 0)} evaluated stops."
        )
    return takeaways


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


def format_stop_efficiency_markdown(
    payload: dict[str, Any],
    *,
    db_path: str | Path = "data/atlas.db",
) -> str:
    """Format a stop-efficiency payload as a Markdown report."""
    summary = payload.get("stop_loss_summary") or {}
    premature = payload.get("premature_stop_analysis") or {}
    budget = payload.get("risk_budget_adherence") or {}
    lines = [
        "# ATLAS Stop-Loss Efficiency",
        "",
        f"Database: `{db_path}` (read-only)"
        f" | timeframe: `{payload.get('timeframe')}`"
        f" | lookahead_bars: {payload.get('lookahead_bars')}"
        f" | atr_period: {payload.get('atr_period')}"
        f" | multipliers: {', '.join(str(m) for m in payload.get('atr_multipliers') or [])}"
        + (
            f" | since_exit_time: `{payload.get('since_exit_time')}`"
            if payload.get("since_exit_time")
            else ""
        )
        + f" | risk_budget_pct: {_fmt_ratio(payload.get('risk_budget_pct'))}"
        + f" | reference_equity: {_fmt_money(payload.get('reference_equity'))}",
        "",
        "> Read-only stop-loss diagnostics. No orders are issued and "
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
            "## Stop-Loss Summary",
            "",
            "| Metric | Value |",
            "| :--- | ---: |",
            f"| Total closed trades | {summary.get('total_closed_trades', 0)} |",
            f"| Stop-loss trades | {summary.get('stop_loss_trades', 0)} |",
            f"| Stop-loss rate | {_fmt_ratio(summary.get('stop_loss_rate'))} |",
            f"| Non-stop trades | {summary.get('non_stop_trades', 0)} |",
            f"| Total stop net PnL | {_fmt_money(summary.get('total_net_pnl'))} |",
            f"| Total stop fees | {_fmt_money(summary.get('total_fees'))} |",
            f"| Total stop gross PnL | {_fmt_money(summary.get('total_gross_pnl'))} |",
            f"| Avg stop net PnL | {_fmt_money(summary.get('avg_net_pnl'))} |",
            f"| Avg stop fee | {_fmt_money(summary.get('avg_fee'))} |",
            f"| Avg stop hold (s) | {_fmt_optional(summary.get('avg_hold_seconds'))} |",
            "",
            "## Premature Stop Analysis",
            "",
            "| Metric | Value |",
            "| :--- | ---: |",
            f"| Covered stops | {premature.get('covered_stops', 0)} |",
            f"| Uncovered stops | {premature.get('uncovered_stops', 0)} |",
            f"| Premature stop count | {premature.get('premature_stop_count', 0)} |",
            f"| Premature stop rate | {_fmt_optional(premature.get('premature_stop_rate'))} |",
            f"| Avg post-stop favorable % | {_fmt_optional(premature.get('avg_post_stop_favorable_pct'))} |",
            "",
            "## Risk Budget Adherence",
            "",
            "| Metric | Value |",
            "| :--- | ---: |",
            f"| Budget amount | {_fmt_money(budget.get('budget_amount'))} |",
            f"| Avg stop-loss amount | {_fmt_optional(budget.get('avg_stop_loss_amount'))} |",
            f"| Max stop-loss amount | {_fmt_optional(budget.get('max_stop_loss_amount'))} |",
            f"| Avg loss-to-budget ratio | {_fmt_optional(budget.get('avg_loss_to_budget_ratio'))} |",
            f"| Stops exceeding budget | {budget.get('stops_exceeding_budget_count', 0)} |",
            f"| Stops exceeding budget rate | {_fmt_ratio(budget.get('stops_exceeding_budget_rate'))} |",
            "",
            "## ATR Multiplier Sensitivity",
            "",
            "| Multiplier | Evaluated | Would still stop | Would survive | Survival rate |",
            "| ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for row in payload.get("atr_multiplier_sensitivity") or []:
        lines.append(
            "| {m:.2f} | {evaluated} | {still} | {survive} | {rate:.4f} |".format(
                m=float(row.get("multiplier") or 0.0),
                evaluated=row.get("evaluated_trades", 0),
                still=row.get("would_still_stop_count", 0),
                survive=row.get("would_survive_count", 0),
                rate=float(row.get("survival_rate") or 0.0),
            )
        )

    lines.extend(
        [
            "",
            "## By Symbol (Stop-Loss Trades)",
            "",
            "| Symbol | Stops | Total net PnL | Avg net PnL | Covered | Premature | Premature rate |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    by_symbol = payload.get("by_symbol") or {}
    if by_symbol:
        for symbol in sorted(by_symbol):
            bucket = by_symbol[symbol]
            lines.append(
                "| {symbol} | {stops} | {net} | {avg} | {covered} | "
                "{premature} | {rate} |".format(
                    symbol=symbol,
                    stops=bucket.get("stop_loss_trades", 0),
                    net=_fmt_money(bucket.get("total_net_pnl")),
                    avg=_fmt_money(bucket.get("avg_net_pnl")),
                    covered=bucket.get("covered_stops", 0),
                    premature=bucket.get("premature_stop_count", 0),
                    rate=_fmt_optional(bucket.get("premature_stop_rate")),
                )
            )
    else:
        lines.append("| (none) | 0 | 0.00 | 0.00 | 0 | 0 | n/a |")
    lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _parse_cli_multipliers(raw: str) -> tuple[float, ...]:
    labels = [t.strip() for t in raw.split(",") if t.strip()]
    if not labels:
        raise ValueError("--multipliers must specify at least one multiplier")
    values: list[float] = []
    for label in labels:
        try:
            values.append(float(label))
        except ValueError:
            raise ValueError(
                f"--multipliers entries must be numbers, got {label!r}"
            ) from None
    return tuple(values)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.stop_efficiency",
        description=(
            "Read-only stop-loss efficiency analysis over ATLAS "
            "closed journal trades and candles."
        ),
    )
    parser.add_argument(
        "--db",
        default="data/atlas.db",
        help="Path to the ATLAS SQLite database (read-only; default: data/atlas.db).",
    )
    parser.add_argument(
        "--timeframe",
        default="5m",
        help="Candle timeframe for lookahead/ATR analysis (default: 5m).",
    )
    parser.add_argument(
        "--lookahead-bars",
        type=int,
        default=6,
        help="Bars after each stop exit to inspect for recovery (default: 6).",
    )
    parser.add_argument(
        "--atr-period",
        type=int,
        default=14,
        help="ATR period for entry-bar ATR (default: 14).",
    )
    parser.add_argument(
        "--multipliers",
        default="1.5,2.0,2.5,3.0",
        help="Comma-separated ATR stop multipliers (default: 1.5,2.0,2.5,3.0).",
    )
    parser.add_argument(
        "--since",
        default=None,
        help="Optional ISO-8601 exit_time filter, e.g. 2026-12-15T16:50:00+00:00.",
    )
    parser.add_argument(
        "--risk-budget-pct",
        type=float,
        default=0.01,
        help="Per-stop risk budget as a fraction of reference equity (default: 0.01).",
    )
    parser.add_argument(
        "--reference-equity",
        type=float,
        default=10_000.0,
        help="Reference equity for the risk budget (default: 10000).",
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
    payload = build_stop_efficiency_from_db(
        db_path=args.db,
        timeframe=args.timeframe,
        lookahead_bars=args.lookahead_bars,
        atr_period=args.atr_period,
        atr_multipliers=_parse_cli_multipliers(args.multipliers),
        since_exit_time=args.since,
        risk_budget_pct=args.risk_budget_pct,
        reference_equity=args.reference_equity,
    )
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(format_stop_efficiency_markdown(payload, db_path=args.db), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
