from scripts.backfill_market_history import expected_timestamps, floor_interval
import pytest


def test_expected_timestamps_are_inclusive_and_aligned():
    assert expected_timestamps(120, 300, 60) == [120, 180, 240, 300]


def test_expected_timestamps_reject_misaligned_range():
    with pytest.raises(ValueError):
        expected_timestamps(120, 301, 60)


def test_floor_interval():
    assert floor_interval(179, 60) == 120
