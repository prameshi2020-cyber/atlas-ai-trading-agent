"""Standalone, strictly read-only Unified Operator Digest for ATLAS.

Opens the SQLite database exclusively in read-only URI mode
(``file:...?mode=ro``, ``uri=True``) — the convention shared by
:mod:`app.analysis.timeframe_comparison`,
:mod:`app.analysis.stop_efficiency`, and
:mod:`app.analysis.intent_audit` — so the source database is never
modified and no ``-wal``/``-shm``/``-journal`` sidecars are created.
All sections are computed from a single read-only pass over the
persisted tables (``paper_account``, ``positions``, ``risk_state``,
``trade_journal``, ``execution_intents``/``pending_intents``, and
``market_candles``); missing tables or empty rows yield deterministic
zeroed/empty structures rather than errors.

Operator questions answered:

* Is the stack healthy right now (fail-closed: any open position
  without a fresh mark on the configured ``timeframe``, a halted risk
  manager, or stuck ``EXECUTING`` intents make the digest
  ``UNHEALTHY``)? Marks mirror
  :class:`app.trading.price_provider.DatabaseMarkPriceProvider`:
  candle ``timestamp`` values are open times, a candle is eligible
  only once closed (``open + timeframe <= as_of``), the latest
  eligible candle with a finite positive close wins, and mark age is
  measured from the candle close time.
* What are cash/equity and the daily-loss / drawdown headroom?
  Equity matches ``PaperBroker`` mark-to-market accounting:
  ``cash + sum(+mark * quantity for LONG) - sum(mark * quantity for
  SHORT)`` (broker cash already deducts LONG cost and credits SHORT
  proceeds at entry, so ``cash + unrealized_pnl`` would be wrong).
  ``realized_daily_pnl_pct`` and ``drawdown_pct`` are fractions
  (not percents): ``daily_loss_headroom_pct`` is
  ``daily_loss_limit_pct + realized_daily_pnl_pct`` when the daily
  fraction is ``<= 0`` and ``daily_loss_limit_pct`` otherwise;
  ``drawdown_headroom_pct`` is ``max_drawdown_pct - drawdown_pct``.
* How did closed trades perform overall versus since the phase
  boundary, and what are the most recent closed trades?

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

from app.config.settings import parse_timeframe

__all__ = [
    "build_operator_digest_from_db",
    "format_operator_digest_markdown",
    "main",
]

DEFAULT_SINCE_EXIT_TIME = "2026-12-15T17:40:00+00:00"
_DAILY_HEADROOM_ALERT_THRESHOLD = 0.005
_TF_MINUTES_RE = re.compile(r"^(\d+)(m|h|d)$")
_INTENT_TABLE_PREFERENCE = ("execution_intents", "pending_intents")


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
    return parsed.astimezone(timezone.utc)


def _parse_required_timestamp(name: str, value: Any) -> datetime:
    parsed = _parse_timestamp(value)
    if parsed is None:
        raise ValueError(f"{name} is not a valid ISO-8601 timestamp: {value!r}")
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


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return math.isfinite(float(value)) and float(value) != 0.0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _normalize_label(value: Any) -> str:
    text = str(value or "").strip().upper()
    return text or "unknown"


def _is_stop_loss(record: dict[str, Any]) -> bool:
    text = str(record.get("exit_reason") or "").strip().lower()
    text = re.sub(r"[_-]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text == "stop loss"


def _timeframe_seconds(timeframe: str) -> int:
    match = _TF_MINUTES_RE.match(timeframe)
    if match is None:  # pragma: no cover - parse_timeframe already gates this
        raise ValueError(f"unsupported timeframe {timeframe!r}")
    value = int(match.group(1))
    unit = match.group(2)
    if unit == "h":
        return value * 3600
    if unit == "d":
        return value * 86400
    return value * 60


def _read_tables(db_path: Path) -> dict[str, list[dict[str, Any]]]:
    """Read every digest table in one RO connection (missing -> [])."""
    conn = sqlite3.connect(_read_only_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        data: dict[str, list[dict[str, Any]]] = {}
        wanted = (
            "paper_account",
            "positions",
            "risk_state",
            "trade_journal",
            "market_candles",
            *_INTENT_TABLE_PREFERENCE,
        )
        for table in wanted:
            if table in tables:
                data[table] = [
                    dict(row) for row in conn.execute(f"SELECT * FROM {table}").fetchall()
                ]
            else:
                data[table] = []
        return data
    finally:
        conn.close()


def _singleton_row(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Row with ``id == 1`` if present, else the first row, else None."""
    for row in rows:
        if row.get("id") == 1:
            return row
    return rows[0] if rows else None


def _latest_marks(
    candle_rows: list[dict[str, Any]],
    *,
    timeframe: str,
    as_of_dt: datetime,
) -> dict[str, tuple[float, float]]:
    """Latest eligible mark per symbol on ``timeframe``.

    Returns ``{symbol: (close_price, age_seconds)}`` where eligibility
    mirrors ``DatabaseMarkPriceProvider`` (candle open + timeframe <=
    ``as_of_dt``), ages are measured from candle close time, and ties
    on open time break toward the later-inserted row.
    """
    delta_seconds = _timeframe_seconds(timeframe)
    delta = timedelta(seconds=delta_seconds)
    cutoff_open = as_of_dt - delta
    best: dict[str, tuple[datetime, int, float]] = {}
    for seq, row in enumerate(candle_rows):
        symbol = str(row.get("symbol") or "").strip().upper()
        tf = str(row.get("timeframe") or "").strip().lower()
        if not symbol or tf != timeframe:
            continue
        open_dt = _parse_timestamp(row.get("timestamp"))
        if open_dt is None or open_dt > cutoff_open:
            continue
        price = _finite_float(row.get("close"))
        if price is None or price <= 0.0:
            continue
        row_id = row.get("id")
        order = row_id if isinstance(row_id, int) and not isinstance(row_id, bool) else seq
        current = best.get(symbol)
        if current is None or (open_dt, order) > (current[0], current[1]):
            best[symbol] = (open_dt, order, price)
    marks: dict[str, tuple[float, float]] = {}
    for symbol, (open_dt, _order, price) in best.items():
        age = (as_of_dt - (open_dt + delta)).total_seconds()
        marks[symbol] = (price, age)
    return marks


def _phase_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
    trades = len(records)
    wins = 0
    losses = 0
    net = 0.0
    fees = 0.0
    stops = 0
    for record in records:
        pnl = _to_float(record.get("pnl"))
        net += pnl
        fees += _to_float(record.get("fee"))
        if pnl > 0.0:
            wins += 1
        elif pnl < 0.0:
            losses += 1
        if _is_stop_loss(record):
            stops += 1
    return {
        "trades": trades,
        "wins": wins,
        "losses": losses,
        "win_rate": (wins / trades) if trades else 0.0,
        "net_pnl": net,
        "total_fees": fees,
        "gross_pnl": net + fees,
        "avg_pnl": (net / trades) if trades else 0.0,
        "stop_loss_count": stops,
    }


def build_operator_digest_from_db(
    db_path: str | Path = "data/atlas.db",
    timeframe: str = "5m",
    max_concurrent_positions: int = 3,
    daily_loss_limit_pct: float = 0.03,
    max_drawdown_pct: float = 0.10,
    max_mark_age_seconds: int | None = None,
    since_exit_time: str = DEFAULT_SINCE_EXIT_TIME,
    recent_trades_limit: int = 5,
    as_of: str | None = None,
) -> dict[str, Any]:
    """Build the read-only unified operator digest payload.

    Raises ``FileNotFoundError`` for a missing database and
    ``ValueError`` for invalid timeframe/limits/since/as_of inputs.
    Missing tables or empty rows yield deterministic zeroed/empty
    structures. ``since_exit_time=None`` disables the phase boundary
    filter (``since_boundary`` then equals ``overall``).
    """
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Database not found: {path}")
    canonical_tf = parse_timeframe(timeframe)
    max_positions = _validate_positive_int(
        "max_concurrent_positions", max_concurrent_positions
    )
    daily_limit = _validate_positive_float(
        "daily_loss_limit_pct", daily_loss_limit_pct
    )
    drawdown_limit = _validate_positive_float(
        "max_drawdown_pct", max_drawdown_pct
    )
    max_age = (
        _timeframe_seconds(canonical_tf)
        if max_mark_age_seconds is None
        else _validate_positive_int("max_mark_age_seconds", max_mark_age_seconds)
    )
    since_dt = (
        None
        if since_exit_time is None
        else _parse_required_timestamp("since_exit_time", since_exit_time)
    )
    recent_limit = _validate_positive_int("recent_trades_limit", recent_trades_limit)
    as_of_dt = (
        datetime.now(timezone.utc)
        if as_of is None
        else _parse_required_timestamp("as_of", as_of)
    )
    as_of_iso = as_of_dt.isoformat()

    data = _read_tables(path)
    account_row = _singleton_row(data["paper_account"]) or {}
    risk_row = _singleton_row(data["risk_state"]) or {}
    marks = _latest_marks(
        data["market_candles"], timeframe=canonical_tf, as_of_dt=as_of_dt
    )

    # --- c) open positions (sorted by symbol) + per-position valuation -----
    issues: list[str] = []
    mark_alerts: list[str] = []
    open_positions: list[dict[str, Any]] = []
    unrealized_total = 0.0
    position_market_value_total = 0.0
    all_marks_fresh = True

    position_rows = [
        row
        for row in data["positions"]
        if str(row.get("symbol") or "").strip()
    ]
    position_rows.sort(
        key=lambda r: (
            str(r.get("symbol") or "").strip().upper(),
            str(r.get("trade_id") or ""),
        )
    )
    for row in position_rows:
        symbol = str(row.get("symbol") or "").strip().upper()
        side = _normalize_label(row.get("side"))
        quantity = _to_float(row.get("quantity"))
        entry_price = _to_float(row.get("entry_price"))
        stop_price = _finite_float(row.get("stop_price"))

        mark_price: float | None = None
        mark_age: float | None = None
        unrealized: float | None = None

        mark = marks.get(symbol)
        if mark is None:
            all_marks_fresh = False
            issues.append(f"no mark quote available for {symbol}")
            mark_alerts.append(f"No mark quote available for {symbol}.")
        else:
            price, age = mark
            mark_age = age
            if age > max_age:
                all_marks_fresh = False
                issues.append(
                    f"stale mark quote for {symbol}: "
                    f"age={age:.0f}s exceeds limit={max_age:.0f}s"
                )
                mark_alerts.append(
                    f"Stale mark quote for {symbol}: "
                    f"age {age:.0f}s exceeds {max_age}s limit."
                )
            else:
                mark_price = price
                if side == "SHORT":
                    unrealized = (entry_price - price) * quantity
                    position_market_value_total -= price * quantity
                else:
                    unrealized = (price - entry_price) * quantity
                    position_market_value_total += price * quantity
                unrealized_total += unrealized

        entry_time = row.get("entry_time")
        trade_id = row.get("trade_id")
        open_positions.append(
            {
                "symbol": symbol,
                "side": side,
                "quantity": quantity,
                "entry_price": entry_price,
                "stop_price": stop_price,
                "mark_price": mark_price,
                "mark_age_seconds": mark_age,
                "unrealized_pnl": unrealized,
                "notional": quantity * entry_price,
                "entry_time": (
                    entry_time if isinstance(entry_time, str) else (
                        None if entry_time is None else str(entry_time)
                    )
                ),
                "trade_id": (
                    trade_id if isinstance(trade_id, str) else (
                        None if trade_id is None else str(trade_id)
                    )
                ),
            }
        )

    # --- d) intent summary -----------------------------------------------------
    intent_rows: list[dict[str, Any]] = []
    for table in _INTENT_TABLE_PREFERENCE:
        if data[table]:
            intent_rows = data[table]
            break
        # An existing-but-empty preferred table falls through to the
        # fallback table, which is likewise empty when absent.
        if table == _INTENT_TABLE_PREFERENCE[0] and data[_INTENT_TABLE_PREFERENCE[1]]:
            intent_rows = data[_INTENT_TABLE_PREFERENCE[1]]
            break
    intent_summary = {
        "pending": 0,
        "executing": 0,
        "executed": 0,
        "failed": 0,
        "expired": 0,
        "total": len(intent_rows),
    }
    _intent_key = {
        "PENDING": "pending",
        "EXECUTING": "executing",
        "EXECUTED": "executed",
        "FAILED": "failed",
        "EXPIRED": "expired",
    }
    for row in intent_rows:
        status = str(row.get("status") or "").strip().upper()
        key = _intent_key.get(status)
        if key is not None:
            intent_summary[key] += 1

    # --- b) account and risk ---------------------------------------------------
    halted = _truthy(risk_row.get("halted"))
    halt_reason_raw = risk_row.get("halt_reason")
    halt_reason = (
        str(halt_reason_raw).strip()
        if isinstance(halt_reason_raw, str) and str(halt_reason_raw).strip()
        else None
    )
    if halted:
        issues.append(
            f"risk manager halted: {halt_reason}" if halt_reason
            else "risk manager halted"
        )
    executing_count = int(intent_summary["executing"])
    if executing_count > 0:
        issues.append(
            f"{executing_count} EXECUTING intent(s) require reconciliation"
        )

    cash = _to_float(account_row.get("cash"))
    unrealized_pnl: float | None = unrealized_total if all_marks_fresh else None
    # PaperBroker mark-to-market: cash already reflects entry cost (-)
    # for LONGs and entry proceeds (+) for SHORTs, so equity adds the
    # signed current market value of open positions, not unrealized PnL.
    equity: float | None = (
        cash + position_market_value_total if all_marks_fresh else None
    )
    equity_peak = _to_float(risk_row.get("equity_peak"))
    day_start_equity = _to_float(risk_row.get("day_start_equity"))
    realized_daily_pnl = _to_float(risk_row.get("realized_daily_pnl"))
    realized_daily_pnl_pct = (
        (realized_daily_pnl / day_start_equity) if day_start_equity > 0 else 0.0
    )
    daily_headroom = (
        daily_limit + realized_daily_pnl_pct
        if realized_daily_pnl_pct <= 0
        else daily_limit
    )
    drawdown_pct: float | None = None
    if equity is not None and equity_peak > 0:
        drawdown_pct = max(0.0, (equity_peak - equity) / equity_peak)
    drawdown_headroom = (
        (drawdown_limit - drawdown_pct) if drawdown_pct is not None else None
    )

    account_and_risk = {
        "cash": cash,
        "unrealized_pnl": unrealized_pnl,
        "equity": equity,
        "equity_peak": equity_peak,
        "day_start_equity": day_start_equity,
        "realized_daily_pnl": realized_daily_pnl,
        "realized_daily_pnl_pct": realized_daily_pnl_pct,
        "daily_loss_headroom_pct": daily_headroom,
        "drawdown_pct": drawdown_pct,
        "drawdown_headroom_pct": drawdown_headroom,
        "halted": halted,
        "halt_reason": halt_reason,
        "open_positions_count": len(open_positions),
        "max_concurrent_positions": max_positions,
    }

    # --- a) health summary ------------------------------------------------------
    health_summary = {
        "status": "UNHEALTHY" if issues else "HEALTHY",
        "issues": issues,
        "as_of": as_of_iso,
        "timeframe": canonical_tf,
        "max_mark_age_seconds": max_age,
    }

    # --- e) phase performance + f) recent closed trades ---------------------------
    closed: list[dict[str, Any]] = [
        row
        for row in data["trade_journal"]
        if str(row.get("status") or "").strip().upper() == "CLOSED"
    ]
    since_records: list[dict[str, Any]] = []
    for record in closed:
        if since_dt is None:
            since_records.append(record)
            continue
        exit_dt = _parse_timestamp(record.get("exit_time"))
        if exit_dt is not None and exit_dt >= since_dt:
            since_records.append(record)
    phase_performance = {
        "overall": _phase_summary(closed),
        "since_boundary": _phase_summary(since_records),
    }

    def _recent_key(item: tuple[int, dict[str, Any], datetime]) -> tuple[datetime, int]:
        seq, row, _dt = item
        row_id = row.get("id")
        order = row_id if isinstance(row_id, int) and not isinstance(row_id, bool) else seq
        return (_dt, order)

    dated: list[tuple[int, dict[str, Any], datetime]] = []
    for seq, record in enumerate(closed):
        exit_dt = _parse_timestamp(record.get("exit_time"))
        if exit_dt is not None:
            dated.append((seq, record, exit_dt))
    dated.sort(key=_recent_key, reverse=True)
    recent_closed_trades: list[dict[str, Any]] = []
    for _seq, record, _dt in dated[:recent_limit]:
        exit_time = record.get("exit_time")
        exit_reason = record.get("exit_reason")
        recent_closed_trades.append(
            {
                "symbol": _normalize_label(record.get("symbol")),
                "side": _normalize_label(record.get("side")),
                "pnl": _to_float(record.get("pnl")),
                "fee": _to_float(record.get("fee")),
                "exit_reason": (
                    exit_reason if isinstance(exit_reason, str) else (
                        None if exit_reason is None else str(exit_reason)
                    )
                ),
                "exit_time": (
                    exit_time if isinstance(exit_time, str) else (
                        None if exit_time is None else str(exit_time)
                    )
                ),
            }
        )

    # --- g) operator alerts ------------------------------------------------------
    alerts: list[str] = []
    if halted:
        alerts.append(
            f"Risk manager halted: {halt_reason}." if halt_reason
            else "Risk manager halted."
        )
    alerts.extend(mark_alerts)
    if executing_count > 0:
        alerts.append(
            f"{executing_count} EXECUTING intent(s) require reconciliation."
        )
    pending_count = int(intent_summary["pending"])
    if pending_count > 0:
        alerts.append(f"{pending_count} PENDING intent(s) awaiting execution.")
    if daily_headroom <= _DAILY_HEADROOM_ALERT_THRESHOLD:
        alerts.append(
            f"Daily loss headroom low: {daily_headroom:.4f} "
            f"(threshold {_DAILY_HEADROOM_ALERT_THRESHOLD:.4f})."
        )
    if (
        drawdown_headroom is not None
        and drawdown_headroom <= _DAILY_HEADROOM_ALERT_THRESHOLD
    ):
        alerts.append(
            f"Drawdown headroom low: {drawdown_headroom:.4f} "
            f"(threshold {_DAILY_HEADROOM_ALERT_THRESHOLD:.4f})."
        )
    if 0 < len(open_positions) >= max_positions:
        alerts.append(
            f"Max concurrent positions reached "
            f"({len(open_positions)}/{max_positions})."
        )
    if not alerts:
        alerts.append(
            "All clear: positions are marked, risk is not halted, "
            "and no intents are stuck."
        )

    payload: dict[str, Any] = {
        "db_path": str(db_path),
        "timeframe": canonical_tf,
        "max_mark_age_seconds": max_age,
        "since_exit_time": since_exit_time,
        "as_of": as_of_iso,
        "health_summary": health_summary,
        "account_and_risk": account_and_risk,
        "open_positions": open_positions,
        "intent_summary": intent_summary,
        "phase_performance": phase_performance,
        "recent_closed_trades": recent_closed_trades,
        "operator_alerts": alerts,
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


def _fmt_optional_money(value: Any) -> str:
    if value is None:
        return "n/a"
    return _fmt_money(value)


def format_operator_digest_markdown(
    payload: dict[str, Any],
    *,
    db_path: str | Path = "data/atlas.db",
) -> str:
    """Format an operator-digest payload as a Markdown report."""
    health = payload.get("health_summary") or {}
    account = payload.get("account_and_risk") or {}
    intents = payload.get("intent_summary") or {}
    phases = payload.get("phase_performance") or {}
    overall = phases.get("overall") or {}
    since_phase = phases.get("since_boundary") or {}

    lines = [
        "# ATLAS Operator Digest",
        "",
        f"Database: `{db_path}` (read-only)"
        f" | timeframe: `{payload.get('timeframe')}`"
        f" | as_of: `{payload.get('as_of')}`"
        f" | max_mark_age_seconds: {payload.get('max_mark_age_seconds')}"
        f" | since_exit_time: `{payload.get('since_exit_time')}`",
        "",
        "> Read-only operator snapshot. No orders are issued and "
        "the source database was not modified.",
        "",
        "## Health Summary",
        "",
        "| Metric | Value |",
        "| :--- | ---: |",
        f"| Status | {health.get('status', 'n/a')} |",
        f"| As of | {health.get('as_of', 'n/a')} |",
        f"| Timeframe | {health.get('timeframe', 'n/a')} |",
        f"| Max mark age (s) | {health.get('max_mark_age_seconds', 'n/a')} |",
        "",
        "Issues:",
        "",
    ]
    health_issues = health.get("issues") or []
    if health_issues:
        lines.extend(f"- {issue}" for issue in health_issues)
    else:
        lines.append("- None.")

    lines.extend(
        [
            "",
            "## Account & Risk",
            "",
            "| Metric | Value |",
            "| :--- | ---: |",
            f"| Cash | {_fmt_money(account.get('cash'))} |",
            f"| Unrealized PnL | {_fmt_optional_money(account.get('unrealized_pnl'))} |",
            f"| Equity | {_fmt_optional_money(account.get('equity'))} |",
            f"| Equity peak | {_fmt_money(account.get('equity_peak'))} |",
            f"| Day-start equity | {_fmt_money(account.get('day_start_equity'))} |",
            f"| Realized daily PnL | {_fmt_money(account.get('realized_daily_pnl'))} |",
            f"| Realized daily PnL % (fraction) | {_fmt_ratio(account.get('realized_daily_pnl_pct'))} |",
            f"| Daily loss headroom % (fraction) | {_fmt_ratio(account.get('daily_loss_headroom_pct'))} |",
            f"| Drawdown % (fraction) | {_fmt_optional(account.get('drawdown_pct'))} |",
            f"| Drawdown headroom % (fraction) | {_fmt_optional(account.get('drawdown_headroom_pct'))} |",
            f"| Halted | {account.get('halted', False)} |",
            f"| Halt reason | {account.get('halt_reason') or 'n/a'} |",
            f"| Open positions | {account.get('open_positions_count', 0)}/{account.get('max_concurrent_positions', 'n/a')} |",
            "",
            "## Open Positions",
            "",
            "| Symbol | Side | Quantity | Entry | Stop | Mark | Mark age (s) | Unrealized PnL | Notional |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    open_positions = payload.get("open_positions") or []
    if open_positions:
        for position in open_positions:
            lines.append(
                "| {symbol} | {side} | {qty} | {entry} | {stop} | {mark} | "
                "{age} | {pnl} | {notional} |".format(
                    symbol=position.get("symbol", "n/a"),
                    side=position.get("side", "n/a"),
                    qty=_fmt_ratio(position.get("quantity")),
                    entry=_fmt_money(position.get("entry_price")),
                    stop=_fmt_optional_money(position.get("stop_price")),
                    mark=_fmt_optional_money(position.get("mark_price")),
                    age=_fmt_optional(position.get("mark_age_seconds")),
                    pnl=_fmt_optional_money(position.get("unrealized_pnl")),
                    notional=_fmt_money(position.get("notional")),
                )
            )
    else:
        lines.append("| (none) | n/a | 0.0000 | 0.00 | n/a | n/a | n/a | n/a | 0.00 |")

    lines.extend(
        [
            "",
            "## Intent Summary",
            "",
            "| Metric | Value |",
            "| :--- | ---: |",
            f"| Pending | {intents.get('pending', 0)} |",
            f"| Executing | {intents.get('executing', 0)} |",
            f"| Executed | {intents.get('executed', 0)} |",
            f"| Failed | {intents.get('failed', 0)} |",
            f"| Expired | {intents.get('expired', 0)} |",
            f"| Total | {intents.get('total', 0)} |",
            "",
            "## Phase Performance",
            "",
            "| Metric | Overall | Since boundary |",
            "| :--- | ---: | ---: |",
            f"| Trades | {overall.get('trades', 0)} | {since_phase.get('trades', 0)} |",
            f"| Wins | {overall.get('wins', 0)} | {since_phase.get('wins', 0)} |",
            f"| Losses | {overall.get('losses', 0)} | {since_phase.get('losses', 0)} |",
            f"| Win rate | {_fmt_ratio(overall.get('win_rate'))} | {_fmt_ratio(since_phase.get('win_rate'))} |",
            f"| Net PnL | {_fmt_money(overall.get('net_pnl'))} | {_fmt_money(since_phase.get('net_pnl'))} |",
            f"| Total fees | {_fmt_money(overall.get('total_fees'))} | {_fmt_money(since_phase.get('total_fees'))} |",
            f"| Gross PnL | {_fmt_money(overall.get('gross_pnl'))} | {_fmt_money(since_phase.get('gross_pnl'))} |",
            f"| Avg PnL | {_fmt_money(overall.get('avg_pnl'))} | {_fmt_money(since_phase.get('avg_pnl'))} |",
            f"| Stop-loss count | {overall.get('stop_loss_count', 0)} | {since_phase.get('stop_loss_count', 0)} |",
            "",
            "## Recent Closed Trades",
            "",
            "| Symbol | Side | PnL | Fee | Exit reason | Exit time |",
            "| :--- | :--- | ---: | ---: | :--- | :--- |",
        ]
    )
    recent = payload.get("recent_closed_trades") or []
    if recent:
        for trade in recent:
            lines.append(
                "| {symbol} | {side} | {pnl} | {fee} | {reason} | {when} |".format(
                    symbol=trade.get("symbol", "n/a"),
                    side=trade.get("side", "n/a"),
                    pnl=_fmt_money(trade.get("pnl")),
                    fee=_fmt_money(trade.get("fee")),
                    reason=trade.get("exit_reason") or "n/a",
                    when=trade.get("exit_time") or "n/a",
                )
            )
    else:
        lines.append("| (none) | n/a | 0.00 | 0.00 | n/a | n/a |")

    lines.extend(["", "## Operator Alerts", ""])
    alerts = payload.get("operator_alerts") or []
    if alerts:
        lines.extend(f"- {alert}" for alert in alerts)
    else:
        lines.append("- No alerts.")
    lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.operator_digest",
        description=(
            "Read-only unified operator digest over ATLAS account, "
            "risk, positions, intents, journal, and candle state."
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
        help="Candle timeframe for mark quotes (default: 5m).",
    )
    parser.add_argument(
        "--max-concurrent-positions",
        type=int,
        default=3,
        help="Maximum concurrent positions for headroom reporting (default: 3).",
    )
    parser.add_argument(
        "--daily-loss-limit-pct",
        type=float,
        default=0.03,
        help="Daily loss limit as a fraction (default: 0.03).",
    )
    parser.add_argument(
        "--max-drawdown-pct",
        type=float,
        default=0.10,
        help="Maximum drawdown as a fraction (default: 0.10).",
    )
    parser.add_argument(
        "--max-mark-age",
        type=int,
        default=None,
        help="Max mark age in seconds (default: timeframe width).",
    )
    parser.add_argument(
        "--since",
        default=DEFAULT_SINCE_EXIT_TIME,
        help="Phase boundary exit_time filter (default: 2026-12-15T17:40:00+00:00).",
    )
    parser.add_argument(
        "--recent-limit",
        type=int,
        default=5,
        help="Maximum recent closed trades to list (default: 5).",
    )
    parser.add_argument(
        "--as-of",
        default=None,
        help="Optional ISO-8601 evaluation timestamp (default: current UTC).",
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
    payload = build_operator_digest_from_db(
        db_path=args.db,
        timeframe=args.timeframe,
        max_concurrent_positions=args.max_concurrent_positions,
        daily_loss_limit_pct=args.daily_loss_limit_pct,
        max_drawdown_pct=args.max_drawdown_pct,
        max_mark_age_seconds=args.max_mark_age,
        since_exit_time=args.since,
        recent_trades_limit=args.recent_limit,
        as_of=args.as_of,
    )
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(format_operator_digest_markdown(payload, db_path=args.db), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
