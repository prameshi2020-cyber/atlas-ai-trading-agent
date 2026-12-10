from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol

from app.database.connection import get_connection


class PortfolioEquityError(ValueError):
    """Raised when reliable portfolio-wide equity cannot be computed safely."""


@dataclass(frozen=True, slots=True)
class MarkQuote:
    """
    A single-symbol mark.

    ``timestamp`` is the candle CLOSE time (candle open time + timeframe):
    the instant the mark price became knowable. It is never the evaluation
    time and never a future candle's close.
    """

    price: float
    timestamp: datetime


class MarkPriceProvider(Protocol):
    def get_mark_quote(
        self, symbol: str, *, evaluation_time: datetime
    ) -> MarkQuote | None:
        ...


_TIMEFRAME_PATTERN = re.compile(r"^(\d+)([smhd])$")


def timeframe_delta(timeframe: str) -> timedelta:
    """Parse a compact timeframe such as ``1m``, ``5m`` or ``1h``."""
    if not isinstance(timeframe, str):
        raise ValueError(f"unsupported timeframe: {timeframe!r}")
    match = _TIMEFRAME_PATTERN.match(timeframe)
    if match is None:
        raise ValueError(f"unsupported timeframe: {timeframe!r}")
    amount = int(match.group(1))
    if amount <= 0:
        raise ValueError(f"unsupported timeframe: {timeframe!r}")
    unit = match.group(2)
    if unit == "s":
        return timedelta(seconds=amount)
    if unit == "m":
        return timedelta(minutes=amount)
    if unit == "h":
        return timedelta(hours=amount)
    return timedelta(days=amount)


def _parse_stored_timestamp(value: object) -> datetime | None:
    """
    Parse a persisted candle timestamp into an aware UTC datetime.

    Returns ``None`` for non-string, unparseable, or NAIVE values so the
    caller can skip the row (fail-closed). Naive timestamps are never
    guessed to be UTC: the schema does not record their intended zone,
    so treating one as UTC could silently shift eligibility.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


class DatabaseMarkPriceProvider:
    """
    Read-only mark-price provider backed by persisted market_candles.

    Temporal correctness (no look-ahead): persisted candle timestamps are
    candle OPEN times. For an evaluation timestamp ``T`` a candle is
    eligible only when ``candle_open_time + timeframe <= T`` — i.e. the
    candle had already closed at evaluation time. The latest eligible
    candle's close is returned with ``timestamp`` set to that close time.

    Timestamp representation: the schema does not enforce a format, but
    every application writer (collector and warmup, via the Binance
    provider) stores aware-UTC ``datetime.isoformat()`` values. This
    provider does NOT rely on lexicographic SQL string ordering being
    chronological: no ``ORDER BY ... LIMIT`` is applied in SQL, because
    string ordering/limits can exclude the chronologically newest
    eligible row when representations differ (e.g. ``T``-separated rows
    sort above space-separated rows for the same date). Instead all
    rows for the symbol/timeframe are fetched and parsed/normalized to
    aware UTC in Python (a trailing ``Z`` or an explicit offset is
    accepted; naive stored values are skipped, never assumed UTC;
    unparseable rows are skipped, failing closed via ``None`` when
    nothing eligible remains) and the eligible candle with the maximum
    parsed open time wins. Ties on parsed open time (the same instant
    stored in two representations) break toward the later-inserted row.

    Staleness (maximum accepted age measured from candle close time to
    the evaluation timestamp) is enforced by the caller
    (``ExecutionEngine.max_mark_age``); this provider guarantees only
    eligibility (no look-ahead) and returns ``None`` when no eligible
    candle exists. It opens SQLite read queries only, never calls any
    external market API, and never substitutes another symbol's price.
    """

    def __init__(self, *, timeframe: str = "1m") -> None:
        self.timeframe = timeframe
        self._delta = timeframe_delta(timeframe)

    def get_mark_quote(
        self, symbol: str, *, evaluation_time: datetime
    ) -> MarkQuote | None:
        if (
            not isinstance(evaluation_time, datetime)
            or evaluation_time.tzinfo is None
            or evaluation_time.utcoffset() is None
        ):
            raise PortfolioEquityError(
                "evaluation_time must be a timezone-aware datetime"
            )

        # Eligible iff candle_open + timeframe <= evaluation_time,
        # i.e. candle_open <= evaluation_time - timeframe.
        cutoff_open = evaluation_time.astimezone(timezone.utc) - self._delta

        connection = None

        best: MarkQuote | None = None
        best_open_time: datetime | None = None
        best_id: int | None = None

        try:
            connection = get_connection()
            # No ORDER BY / LIMIT: timestamp is unconstrained TEXT, so
            # SQL string ordering is not chronological under mixed
            # representations and a LIMIT could drop the newest eligible
            # candle. All rows for the symbol/timeframe are selected by
            # parsed aware-UTC time in Python below. Rows are streamed
            # (not fetchall()) so peak memory stays constant in the
            # size of the candle history; selection semantics are
            # unchanged.
            cursor = connection.execute(
                """
                SELECT id, close, timestamp
                FROM market_candles
                WHERE symbol = ?
                  AND timeframe = ?
                """,
                (symbol, self.timeframe),
            )

            for row in cursor:
                open_time = _parse_stored_timestamp(row["timestamp"])
                if open_time is None or open_time > cutoff_open:
                    continue
                try:
                    price = float(row["close"])
                except (TypeError, ValueError):
                    continue
                row_id = row["id"]
                if (
                    best_open_time is None
                    or open_time > best_open_time
                    or (open_time == best_open_time and row_id > best_id)
                ):
                    best_open_time = open_time
                    best_id = row_id
                    best = MarkQuote(
                        price=price,
                        timestamp=open_time + self._delta,
                    )
        except sqlite3.OperationalError:
            return None
        finally:
            if connection is not None:
                connection.close()

        return best
