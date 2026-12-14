"""
Stage 7: Stop-loss breach scan and naive entry_time normalization tests.
"""

from datetime import timezone

import pytest

from app.market.models import Candle
from tests.test_deferred_execution import (
    Sides,
    at,
    bar,
    get_position,
    journal_rows,
    make_runner,
)


def _to_candles(bars: list[dict], symbol: str = "BTCUSDT") -> list[Candle]:
    return [
        Candle(
            symbol=symbol,
            timeframe=b.get("timeframe", "1m"),
            open=b["open"],
            high=b["high"],
            low=b["low"],
            close=b["close"],
            volume=b.get("volume", 0.0),
            timestamp=b["timestamp"],
        )
        for b in bars
    ]


def test_legacy_naive_entry_time_is_normalized_and_scans_historical_breach():
    runner = make_runner()
    naive_entry_ts = at(0).replace(tzinfo=None)

    open_result = runner.open(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=naive_entry_ts,
    )
    assert open_result.execution is not None
    assert open_result.execution.result.success is True

    position = get_position(runner)
    assert position is not None
    assert position.entry_time.tzinfo == timezone.utc
    assert position.entry_time == at(0)

    bars = _to_candles(
        [
            bar(0, 100.0, 102.0, 98.0, 101.0),  # entry bar, no breach
            bar(1, 101.0, 101.5, 94.0, 96.0),   # historical breach (low 94 <= 95)
            bar(2, 96.0, 103.0, 96.0, 102.0),   # latest bar recovered above stop
        ]
    )

    breach = runner._find_stop_breach(position, bars)
    assert breach is not None
    assert breach.timestamp == at(1)


def test_deferred_aware_entry_time_ignores_prior_candles_and_scans_from_entry():
    runner = make_runner()
    open_result = runner.open(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=at(1),
    )
    assert open_result.execution is not None
    assert open_result.execution.result.success is True
    position = get_position(runner)

    bars = _to_candles(
        [
            bar(0, 100.0, 101.0, 90.0, 99.0),   # before entry -> must be ignored
            bar(1, 100.0, 102.0, 96.0, 101.0),  # entry bar -> no breach
            bar(2, 101.0, 101.0, 94.5, 97.0),   # breach on bar 2
        ]
    )

    breach = runner._find_stop_breach(position, bars)
    assert breach is not None
    assert breach.timestamp == at(2)


def test_stop_exit_price_fills_at_open_when_candle_gaps_through_stop():
    runner = make_runner()

    # LONG gap down through stop (open 92 < stop 95 -> fill at 92)
    runner.open(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=at(0),
    )
    bars = [
        bar(0, 100.0, 101.0, 98.0, 100.0),
        bar(1, 92.0, 94.0, 91.0, 93.0),
    ]

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=bars,
        strategy=Sides("FLAT"),
        timestamp=at(1),
    )

    assert result.action == "CLOSE"
    assert result.reason == "stop loss"
    assert result.execution is not None
    assert result.execution.result.execution_price == pytest.approx(92.0)
    assert get_position(runner) is None
    assert len(journal_rows()) == 1
    assert journal_rows()[0]["exit_price"] == pytest.approx(92.0)
