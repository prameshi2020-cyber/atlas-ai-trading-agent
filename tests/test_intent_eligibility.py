"""
The exact boundary between an eligible next candle and a stale candle.

For source S, step T and newest candle L:
    L <  S + T  -> WAIT
    L == S + T  -> EXECUTE
    L >  S + T  -> EXPIRE   (no grace period, ever)
"""

from datetime import datetime, timedelta, timezone

import pytest

from app.trading.intent_eligibility import (
    EXECUTE,
    EXPIRE,
    WAIT,
    evaluate_intent_eligibility,
    timeframe_to_timedelta,
)


S = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
ONE_MINUTE = timedelta(minutes=1)
MICROSECOND = timedelta(microseconds=1)


def decide(latest, step=ONE_MINUTE, source=S):
    return evaluate_intent_eligibility(
        source_candle_timestamp=source,
        latest_candle_timestamp=latest,
        timeframe_step=step,
    ).action


@pytest.mark.parametrize(
    "latest, expected",
    [
        (S - ONE_MINUTE, WAIT),               # data older than the source
        (S, WAIT),                            # source itself: successor not yet received
        (S + MICROSECOND, WAIT),
        (S + ONE_MINUTE - MICROSECOND, WAIT), # one tick before the successor
        (S + ONE_MINUTE, EXECUTE),            # the immediate successor
        (S + ONE_MINUTE + MICROSECOND, EXPIRE),  # one tick past it
        (S + 2 * ONE_MINUTE, EXPIRE),         # one candle late is NOT allowed
        (S + 10 * ONE_MINUTE, EXPIRE),
    ],
)
def test_exact_boundary_for_one_minute_candles(latest, expected):
    assert decide(latest) == expected


@pytest.mark.parametrize(
    "step",
    [timedelta(minutes=5), timedelta(minutes=15), timedelta(hours=4), timedelta(days=1)],
)
def test_boundary_scales_with_the_timeframe(step):
    assert decide(S + step - MICROSECOND, step) == WAIT
    assert decide(S + step, step) == EXECUTE
    assert decide(S + step + MICROSECOND, step) == EXPIRE
    assert decide(S + 2 * step, step) == EXPIRE


def test_equal_instants_in_different_utc_offsets_are_eligible():
    plus_three = timezone(timedelta(hours=3))

    assert decide((S + ONE_MINUTE).astimezone(plus_three)) == EXECUTE
    assert (
        decide(S + ONE_MINUTE, source=S.astimezone(plus_three)) == EXECUTE
    )


def test_expiry_reason_names_the_historical_candle_rule():
    decision = evaluate_intent_eligibility(
        source_candle_timestamp=S,
        latest_candle_timestamp=S + 3 * ONE_MINUTE,
        timeframe_step=ONE_MINUTE,
    )

    assert decision.action == EXPIRE
    assert "historical candle" in decision.reason


def test_mixing_naive_and_aware_timestamps_raises_instead_of_guessing():
    with pytest.raises(TypeError):
        evaluate_intent_eligibility(
            source_candle_timestamp=S,
            latest_candle_timestamp=datetime(2026, 1, 1, 12, 1),
            timeframe_step=ONE_MINUTE,
        )


@pytest.mark.parametrize("step", [timedelta(0), timedelta(seconds=-60)])
def test_non_positive_step_is_rejected(step):
    with pytest.raises(ValueError):
        decide(S + ONE_MINUTE, step)


@pytest.mark.parametrize(
    "timeframe, expected",
    [
        ("1m", timedelta(minutes=1)),
        ("5m", timedelta(minutes=5)),
        ("15m", timedelta(minutes=15)),
        ("1h", timedelta(hours=1)),
        ("4h", timedelta(hours=4)),
        ("1d", timedelta(days=1)),
    ],
)
def test_timeframe_parsing(timeframe, expected):
    assert timeframe_to_timedelta(timeframe) == expected


@pytest.mark.parametrize(
    "bad", ["unknown", "", "0m", "1x", "1.5m", "m", "-1m", "1M", " 1m"]
)
def test_unsupported_timeframes_are_rejected(bad):
    with pytest.raises(ValueError):
        timeframe_to_timedelta(bad)
