from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class ProtocolModel(StrEnum):
    UTXO = "utxo"
    ACCOUNT = "account"
    EXTENDED_UTXO = "extended_utxo"
    OTHER = "other"


class ObservationStatus(StrEnum):
    OBSERVED = "observed"
    REVISED = "revised"
    ESTIMATED = "estimated"
    INCOMPLETE = "incomplete"


class FreshnessStatus(StrEnum):
    FRESH = "fresh"
    STALE = "stale"
    UNKNOWN = "unknown"


class FinalityStatus(StrEnum):
    FINAL = "final"
    UNFINALIZED = "unfinalized"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ProviderDefinition:
    """Versioned provider semantics; never infer equivalence from metric names."""

    chain: str
    protocol_model: ProtocolModel
    provider: str
    metric_id: str
    methodology_version: str
    semantic_key: str
    unit: str
    aggregation_window: str
    timezone: str
    entity_scope: str
    inclusion_rules: tuple[str, ...] = ()
    exclusion_rules: tuple[str, ...] = ()
    denominator: str = "none"
    supply_basis: str = "not_applicable"
    decimals: int | None = None


@dataclass(frozen=True, slots=True)
class RawObservation:
    """Immutable provider payload metadata plus the unmodified raw numeric value."""

    observation_id: str
    chain: str
    protocol_model: ProtocolModel
    network: str
    asset_id: str
    provider: str
    metric_id: str
    methodology_version: str
    semantic_key: str
    window_start: datetime
    window_end: datetime
    aggregation_window: str
    timezone: str
    raw_value: Decimal
    raw_unit: str
    decimals: int | None
    retrieved_at: datetime
    event_timestamp: datetime | None = None
    provider_computed_at: datetime | None = None
    provider_published_at: datetime | None = None
    status: ObservationStatus = ObservationStatus.OBSERVED
    freshness: FreshnessStatus = FreshnessStatus.UNKNOWN
    finality: FinalityStatus = FinalityStatus.UNKNOWN
    block_height: int | None = None
    block_hash: str | None = None
    revision_id: str | None = None
    supersedes_observation_id: str | None = None
    pit_coverage_start: datetime | None = None
    point_in_time_available_at: datetime | None = None
    quality_flags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class NormalizedMetric:
    """A normalized value with explicit comparability and point-in-time gates."""

    raw_observation_id: str
    metric_name: str
    chain: str
    protocol_model: ProtocolModel
    value: Decimal
    unit: str
    aggregation_window: str
    timezone: str
    denominator: str
    supply_basis: str
    comparability_key: str
    comparability_reviewed: bool = False
    point_in_time_eligible: bool = False
    quality_flags: tuple[str, ...] = ()


def _aware(value: datetime | None) -> bool:
    return value is not None and value.tzinfo is not None and value.utcoffset() is not None


def validate_observation(
    observation: RawObservation,
    definition: ProviderDefinition,
) -> tuple[str, ...]:
    """Return deterministic contract violations; performs no I/O or mutation."""
    issues: list[str] = []
    for field_name in (
        "chain", "protocol_model", "provider", "metric_id", "methodology_version",
        "semantic_key", "aggregation_window", "timezone",
    ):
        if getattr(observation, field_name) != getattr(definition, field_name):
            issues.append(f"{field_name} does not match provider definition")
    if observation.raw_unit != definition.unit:
        issues.append("raw_unit does not match provider definition")
    if observation.decimals != definition.decimals:
        issues.append("decimals does not match provider definition")
    if not observation.observation_id.strip():
        issues.append("observation_id must be non-empty")
    if not observation.network.strip() or not observation.asset_id.strip():
        issues.append("network and asset_id must be non-empty")
    if not isinstance(observation.raw_value, Decimal) or not observation.raw_value.is_finite():
        issues.append("raw_value must be a finite Decimal")
    if observation.decimals is not None and (
        isinstance(observation.decimals, bool) or observation.decimals < 0
    ):
        issues.append("decimals must be a non-negative integer or None")
    if not _aware(observation.window_start) or not _aware(observation.window_end):
        issues.append("window timestamps must be timezone-aware")
    elif observation.window_start >= observation.window_end:
        issues.append("window_start must be earlier than window_end")
    for field_name in (
        "retrieved_at", "event_timestamp", "provider_computed_at",
        "provider_published_at", "pit_coverage_start", "point_in_time_available_at",
    ):
        value = getattr(observation, field_name)
        if value is not None and not _aware(value):
            issues.append(f"{field_name} must be timezone-aware")
    if not _aware(observation.retrieved_at):
        issues.append("retrieved_at is required and must be timezone-aware")
    else:
        for field_name in ("provider_computed_at", "provider_published_at"):
            value = getattr(observation, field_name)
            if _aware(value) and value > observation.retrieved_at:
                issues.append(f"{field_name} cannot be later than retrieved_at")
    try:
        ZoneInfo(observation.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        issues.append("timezone must be a recognized IANA timezone")
    if observation.block_height is not None and (
        isinstance(observation.block_height, bool)
        or not isinstance(observation.block_height, int)
        or observation.block_height < 0
    ):
        issues.append("block_height must be a non-negative integer")
    if (observation.block_height is None) != (observation.block_hash is None):
        issues.append("block_height and block_hash must be supplied together")
    if observation.status == ObservationStatus.REVISED and not (
        observation.revision_id or observation.supersedes_observation_id
    ):
        issues.append("revised observations require revision_id or supersedes_observation_id")
    if observation.supersedes_observation_id == observation.observation_id:
        issues.append("an observation cannot supersede itself")
    if (
        _aware(observation.pit_coverage_start)
        and _aware(observation.window_start)
        and observation.pit_coverage_start > observation.window_start
    ):
        issues.append("PIT coverage cannot begin after the observation window")
    return tuple(issues)


def are_comparable(left: NormalizedMetric, right: NormalizedMetric) -> bool:
    """Fail closed unless an explicit review approved the same semantic contract."""
    if not left.comparability_reviewed or not right.comparability_reviewed:
        return False
    fields = (
        "comparability_key", "unit", "aggregation_window",
        "timezone", "denominator", "supply_basis",
    )
    return all(getattr(left, field) == getattr(right, field) for field in fields)
