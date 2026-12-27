from datetime import datetime, timedelta, timezone

import pytest

from app.analysis.point_in_time_event_alignment import (
    MarketDecisionCutoff,
    PointInTimeEvent,
    align_events_asof_market_cutoffs,
    validate_event_timeline,
)


UTC = timezone.utc
BASE = datetime(2026, 1, 1, tzinfo=UTC)


def event(revision="r1", available=1, value=10, supersedes=None):
    return PointInTimeEvent(
        event_id="CPI-2026-01",
        source_id="official-statistics",
        event_type="CPI",
        event_time=BASE,
        published_at=BASE + timedelta(hours=available - 1),
        available_at=BASE + timedelta(hours=available),
        revision_id=revision,
        value=value,
        unit="index",
        supersedes_revision_id=supersedes,
    )


def cutoff(symbol="BTCUSD", decision_hour=2, market_hour=2, available_hour=2):
    return MarketDecisionCutoff(
        symbol=symbol,
        market_timestamp=BASE + timedelta(hours=market_hour),
        market_available_at=BASE + timedelta(hours=available_hour),
        decision_at=BASE + timedelta(hours=decision_hour),
    )


def test_valid_timeline_and_revision_chain():
    report = validate_event_timeline([
        event(),
        event("r2", available=3, value=10.2, supersedes="r1"),
    ])
    assert report.status == "VALID"
    assert not report.hard_failures


def test_published_after_available_is_blocked():
    bad = PointInTimeEvent(
        event_id="E", source_id="S", event_type="RATE",
        event_time=BASE, published_at=BASE + timedelta(hours=2),
        available_at=BASE + timedelta(hours=1), revision_id="r1",
        value=1.0, unit="pct",
    )
    assert validate_event_timeline([bad]).status == "BLOCKED"


def test_duplicate_revision_is_blocked():
    report = validate_event_timeline([event(), event()])
    assert report.status == "BLOCKED"
    assert any("unique_revision" in item for item in report.hard_failures)


def test_superseded_revision_must_preexist():
    report = validate_event_timeline([event("r2", available=3, supersedes="missing")])
    assert report.status == "BLOCKED"


def test_revision_chain_rejects_two_children_superseding_the_same_parent():
    report = validate_event_timeline([
        event("r1", available=1),
        event("r2", available=2, supersedes="r1"),
        event("r3", available=3, supersedes="r1"),
    ])
    assert report.status == "BLOCKED"
    assert any("single_successor" in item for item in report.hard_failures)


def test_latest_available_vintage_selected_without_lookahead():
    events = [
        event("r1", available=1, value=10),
        event("r2", available=3, value=11, supersedes="r1"),
        event("r3", available=5, value=12, supersedes="r2"),
    ]
    result = align_events_asof_market_cutoffs(
        events,
        [cutoff(decision_hour=2), cutoff(symbol="ETHUSD", decision_hour=4)],
    )
    assert result.aligned["revision_id"].tolist() == ["r1", "r2"]
    assert result.aligned["value"].tolist() == [10, 11]
    assert result.excluded_future_vintages == 3


def test_event_published_but_not_yet_available_is_excluded():
    late = event("r1", available=4)
    result = align_events_asof_market_cutoffs([late], [cutoff(decision_hour=3)])
    assert result.aligned.empty
    assert result.cutoffs_without_available_events == 1


def test_market_data_must_be_available_before_decision():
    with pytest.raises(ValueError, match="decision cannot precede"):
        align_events_asof_market_cutoffs([event()], [cutoff(decision_hour=1, available_hour=2)])


def test_market_data_cannot_be_available_before_market_timestamp():
    with pytest.raises(ValueError, match="market data cannot be available"):
        align_events_asof_market_cutoffs([event()], [cutoff(decision_hour=2, market_hour=2, available_hour=1)])


def test_naive_event_timestamp_is_blocked():
    bad = PointInTimeEvent(
        event_id="E", source_id="S", event_type="RATE",
        event_time=datetime(2026, 1, 1), published_at=BASE,
        available_at=BASE, revision_id="r1", value=1.0, unit="pct",
    )
    assert validate_event_timeline([bad]).status == "BLOCKED"


def test_empty_event_history_is_blocked():
    assert validate_event_timeline([]).status == "BLOCKED"


def test_no_events_available_returns_explicit_empty_schema():
    result = align_events_asof_market_cutoffs([], [cutoff()])
    assert result.aligned.empty
    assert list(result.aligned.columns)[0:4] == [
        "symbol", "market_timestamp", "market_available_at", "decision_at"
    ]


def test_duplicate_decision_cutoff_rejected():
    with pytest.raises(ValueError, match="duplicate symbol/decision"):
        align_events_asof_market_cutoffs([event()], [cutoff(), cutoff()])


def test_non_finite_event_value_rejected():
    bad = event(value=float("nan"))
    assert validate_event_timeline([bad]).status == "BLOCKED"
