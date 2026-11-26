"""
Strict next-candle eligibility for deferred execution intents.

A signal generated from candle `S` (the intent's source candle) may execute
only at the OPEN of the immediate chronological successor candle
`E = S + timeframe`, and only while that candle is the newest candle the
system has just received. This module contains the pure decision function
so the exact boundary between "eligible next candle" and "stale candle" is
defined, and tested, in one place.

Boundary, for source S, step T, and the newest candle timestamp L:

    L <  S + T   ->  WAIT     the successor candle has not been received
    L == S + T   ->  EXECUTE  fill at L's OPEN
    L >  S + T   ->  EXPIRE   the execution candle has already passed

There is no grace period: an intent is never executed one candle late, never
at a later candle's open and never at the current market price.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta


WAIT = "WAIT"
EXECUTE = "EXECUTE"
EXPIRE = "EXPIRE"

_TIMEFRAME_PATTERN = re.compile(r"^(\d+)([mhd])$")

_UNIT_TO_SECONDS = {"m": 60, "h": 3600, "d": 86400}


@dataclass(frozen=True, slots=True)
class EligibilityDecision:
    action: str
    reason: str


def timeframe_to_timedelta(timeframe: str) -> timedelta:
    """Parse a timeframe such as '1m', '15m', '4h' or '1d'."""
    match = _TIMEFRAME_PATTERN.match(str(timeframe))

    if match is None:
        raise ValueError(f"unsupported timeframe: {timeframe!r}")

    amount = int(match.group(1))

    if amount <= 0:
        raise ValueError(f"unsupported timeframe: {timeframe!r}")

    return timedelta(seconds=amount * _UNIT_TO_SECONDS[match.group(2)])


def evaluate_intent_eligibility(
    *,
    source_candle_timestamp: datetime,
    latest_candle_timestamp: datetime,
    timeframe_step: timedelta,
) -> EligibilityDecision:
    """
    Decide what to do with a PENDING intent given the newest candle.

    Both timestamps must be timezone-aware; mixing naive and aware values
    raises TypeError by design rather than guessing.
    """
    if timeframe_step <= timedelta(0):
        raise ValueError("timeframe_step must be positive")

    execution_timestamp = source_candle_timestamp + timeframe_step

    if latest_candle_timestamp < execution_timestamp:
        return EligibilityDecision(
            WAIT,
            "execution candle has not been received yet",
        )

    if latest_candle_timestamp == execution_timestamp:
        return EligibilityDecision(
            EXECUTE,
            "latest candle is the immediate successor of the source candle",
        )

    return EligibilityDecision(
        EXPIRE,
        "execution candle already passed before the intent became "
        "eligible; refusing to execute on a historical candle",
    )
