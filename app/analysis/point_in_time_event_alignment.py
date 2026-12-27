from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
from typing import Any

import pandas as pd


@dataclass(frozen=True, slots=True)
class PointInTimeEvent:
    """One published event vintage, including when it became usable by a system."""

    event_id: str
    source_id: str
    event_type: str
    event_time: datetime
    published_at: datetime
    available_at: datetime
    revision_id: str
    value: float | int | str | None
    unit: str
    supersedes_revision_id: str | None = None


@dataclass(frozen=True, slots=True)
class MarketDecisionCutoff:
    """The actual information cutoff for one market observation and decision."""

    symbol: str
    market_timestamp: datetime
    market_available_at: datetime
    decision_at: datetime


@dataclass(frozen=True, slots=True)
class EventTimelineReport:
    status: str
    hard_failures: tuple[str, ...]
    warnings: tuple[str, ...]
    checks: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "hard_failures": list(self.hard_failures),
            "warnings": list(self.warnings),
            "checks": list(self.checks),
            "advisory_only": True,
            "execution_authority": "none",
        }


@dataclass(frozen=True, slots=True)
class PointInTimeAlignmentResult:
    aligned: pd.DataFrame
    cutoffs_checked: int
    cutoffs_without_available_events: int
    excluded_future_vintages: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "aligned_rows": len(self.aligned),
            "cutoffs_checked": self.cutoffs_checked,
            "cutoffs_without_available_events": self.cutoffs_without_available_events,
            "excluded_future_vintages": self.excluded_future_vintages,
            "selection_rule": "latest event vintage with available_at <= decision_at",
            "timestamps": "timezone-aware inputs normalized to UTC",
            "forward_fill": False,
            "advisory_only": True,
            "execution_authority": "none",
        }


def _aware(value: Any) -> bool:
    return (
        isinstance(value, datetime)
        and value.tzinfo is not None
        and value.utcoffset() is not None
    )


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_event_timeline(
    events: list[PointInTimeEvent] | tuple[PointInTimeEvent, ...],
) -> EventTimelineReport:
    """Validate event publication, availability, and revision chronology."""
    if not isinstance(events, (list, tuple)):
        raise TypeError("events must be a list or tuple")
    if not all(isinstance(item, PointInTimeEvent) for item in events):
        raise TypeError("all events must be PointInTimeEvent instances")

    failures: list[str] = []
    warnings: list[str] = []
    checks: list[dict[str, Any]] = []

    def check(name: str, passed: bool, detail: str) -> None:
        checks.append({"id": name, "passed": bool(passed), "detail": detail})
        if not passed:
            failures.append(f"{name}: {detail}")

    check("non_empty", bool(events), "at least one event vintage is required")
    identities: set[tuple[str, str]] = set()
    grouped: dict[str, list[PointInTimeEvent]] = {}
    for index, item in enumerate(events):
        prefix = f"event[{index}]"
        for field in ("event_id", "source_id", "event_type", "revision_id", "unit"):
            check(f"{prefix}:{field}", _nonempty(getattr(item, field)), f"{field} must be non-empty")
        timestamps = (item.event_time, item.published_at, item.available_at)
        check(
            f"{prefix}:timezone_aware",
            all(_aware(value) for value in timestamps),
            "event, publication, and availability timestamps must be timezone-aware",
        )
        if all(_aware(value) for value in timestamps):
            check(
                f"{prefix}:publication_before_availability",
                item.published_at <= item.available_at,
                "a vintage cannot be available before it is published",
            )
        if isinstance(item.value, (int, float)) and not isinstance(item.value, bool):
            check(
                f"{prefix}:finite_value",
                math.isfinite(float(item.value)),
                "numeric event values must be finite",
            )
        else:
            check(
                f"{prefix}:value_type",
                item.value is None or isinstance(item.value, str),
                "event value must be finite numeric, text, or None",
            )
        identity = (item.event_id, item.revision_id)
        check(f"{prefix}:unique_revision", identity not in identities, "event/revision identity must be unique")
        identities.add(identity)
        grouped.setdefault(item.event_id, []).append(item)

    for event_id, vintages in grouped.items():
        valid_times = all(_aware(v.available_at) and _aware(v.event_time) for v in vintages)
        if not valid_times:
            continue
        ordered = sorted(vintages, key=lambda v: v.available_at.astimezone(timezone.utc))
        check(
            f"{event_id}:unique_availability",
            len({v.available_at.astimezone(timezone.utc) for v in ordered}) == len(ordered),
            "two revisions of one event cannot share an availability timestamp",
        )
        check(
            f"{event_id}:stable_identity",
            len({(v.source_id, v.event_type, v.event_time.astimezone(timezone.utc), v.unit) for v in ordered}) == 1,
            "revisions must refer to the same source, event type, event time, and unit",
        )
        revision_ids = {v.revision_id for v in ordered}
        superseded_by: dict[str, str] = {}
        for index, vintage in enumerate(ordered):
            if vintage.supersedes_revision_id is None:
                if index > 0:
                    warnings.append(
                        f"{event_id}:revision_chain: revision {vintage.revision_id} does not name the prior vintage it supersedes"
                    )
                continue
            prior = next(
                (candidate for candidate in ordered if candidate.revision_id == vintage.supersedes_revision_id),
                None,
            )
            valid_parent = (
                prior is not None
                and prior.available_at.astimezone(timezone.utc) < vintage.available_at.astimezone(timezone.utc)
            )
            check(
                f"{event_id}:{vintage.revision_id}:supersedes",
                valid_parent,
                "superseded revision must exist and have become available earlier",
            )
            if valid_parent:
                previous_child = superseded_by.get(vintage.supersedes_revision_id)
                check(
                    f"{event_id}:{vintage.revision_id}:single_successor",
                    previous_child is None,
                    "a revision cannot be superseded by multiple distinct revisions",
                )
                superseded_by[vintage.supersedes_revision_id] = vintage.revision_id
        if len(revision_ids) != len(ordered):
            check(f"{event_id}:revision_ids", False, "revision IDs must be unique within an event")

    return EventTimelineReport(
        status="BLOCKED" if failures else ("REVIEW_REQUIRED" if warnings else "VALID"),
        hard_failures=tuple(failures),
        warnings=tuple(warnings),
        checks=tuple(checks),
    )


def align_events_asof_market_cutoffs(
    events: list[PointInTimeEvent] | tuple[PointInTimeEvent, ...],
    cutoffs: list[MarketDecisionCutoff] | tuple[MarketDecisionCutoff, ...],
) -> PointInTimeAlignmentResult:
    """Attach only the latest event vintage available by each decision cutoff.

    The caller must supply the actual market-data availability and decision
    timestamps. This function never infers publication latency, forward-fills,
    or uses a revision that became available after the decision.
    """
    report = validate_event_timeline(events)
    if events and report.hard_failures:
        raise ValueError("invalid event timeline: " + "; ".join(report.hard_failures))
    if not isinstance(cutoffs, (list, tuple)):
        raise TypeError("cutoffs must be a list or tuple")
    if not all(isinstance(item, MarketDecisionCutoff) for item in cutoffs):
        raise TypeError("all cutoffs must be MarketDecisionCutoff instances")

    normalized_cutoffs: list[tuple[str, datetime, datetime, datetime]] = []
    seen: set[tuple[str, datetime]] = set()
    for index, item in enumerate(cutoffs):
        if not _nonempty(item.symbol):
            raise ValueError(f"cutoff[{index}] symbol must be non-empty")
        if not all(_aware(value) for value in (
            item.market_timestamp, item.market_available_at, item.decision_at
        )):
            raise ValueError(f"cutoff[{index}] timestamps must be timezone-aware")
        market_ts = item.market_timestamp.astimezone(timezone.utc)
        market_available = item.market_available_at.astimezone(timezone.utc)
        decision = item.decision_at.astimezone(timezone.utc)
        if market_available < market_ts:
            raise ValueError(f"cutoff[{index}] market data cannot be available before its market timestamp")
        if decision < market_available:
            raise ValueError(f"cutoff[{index}] decision cannot precede market-data availability")
        key = (item.symbol.strip().upper(), decision)
        if key in seen:
            raise ValueError("duplicate symbol/decision cutoff")
        seen.add(key)
        normalized_cutoffs.append((key[0], market_ts, market_available, decision))

    normalized_events = [
        item for item in events
        if all(_aware(value) for value in (item.event_time, item.published_at, item.available_at))
    ]
    grouped: dict[str, list[PointInTimeEvent]] = {}
    for item in normalized_events:
        grouped.setdefault(item.event_id, []).append(item)
    for vintages in grouped.values():
        vintages.sort(key=lambda item: item.available_at.astimezone(timezone.utc))

    rows: list[dict[str, Any]] = []
    empty_count = 0
    excluded = 0
    for symbol, market_ts, market_available, decision in normalized_cutoffs:
        cutoff_has_event = False
        for event_id, vintages in grouped.items():
            eligible = [
                vintage for vintage in vintages
                if vintage.published_at.astimezone(timezone.utc) <= decision
                and vintage.available_at.astimezone(timezone.utc) <= decision
            ]
            excluded += sum(
                1 for vintage in vintages
                if vintage.available_at.astimezone(timezone.utc) > decision
            )
            if not eligible:
                continue
            selected = eligible[-1]
            cutoff_has_event = True
            rows.append({
                "symbol": symbol,
                "market_timestamp": market_ts,
                "market_available_at": market_available,
                "decision_at": decision,
                "event_id": selected.event_id,
                "source_id": selected.source_id,
                "event_type": selected.event_type,
                "event_time": selected.event_time.astimezone(timezone.utc),
                "published_at": selected.published_at.astimezone(timezone.utc),
                "available_at": selected.available_at.astimezone(timezone.utc),
                "revision_id": selected.revision_id,
                "value": selected.value,
                "unit": selected.unit,
                "supersedes_revision_id": selected.supersedes_revision_id,
            })
        if not cutoff_has_event:
            empty_count += 1

    columns = [
        "symbol", "market_timestamp", "market_available_at", "decision_at",
        "event_id", "source_id", "event_type", "event_time", "published_at",
        "available_at", "revision_id", "value", "unit", "supersedes_revision_id",
    ]
    aligned = pd.DataFrame(rows, columns=columns)
    return PointInTimeAlignmentResult(
        aligned=aligned,
        cutoffs_checked=len(normalized_cutoffs),
        cutoffs_without_available_events=empty_count,
        excluded_future_vintages=excluded,
    )
