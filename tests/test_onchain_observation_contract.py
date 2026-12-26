from datetime import datetime, timezone
from decimal import Decimal

from app.knowledge.onchain_contract import (
    FinalityStatus,
    FreshnessStatus,
    NormalizedMetric,
    ObservationStatus,
    ProtocolModel,
    ProviderDefinition,
    RawObservation,
    are_comparable,
    validate_observation,
)


UTC = timezone.utc


def definition(**overrides):
    values = {
        "chain": "ethereum",
        "protocol_model": ProtocolModel.ACCOUNT,
        "provider": "glassnode",
        "metric_id": "addresses.active_count",
        "methodology_version": "2026-01",
        "semantic_key": "successful_tx_sender_receiver",
        "unit": "addresses",
        "aggregation_window": "1d",
        "timezone": "UTC",
        "entity_scope": "externally_owned_and_contract_accounts",
        "inclusion_rules": ("successful transactions",),
        "exclusion_rules": ("failed transactions",),
        "decimals": 0,
    }
    values.update(overrides)
    return ProviderDefinition(**values)


def observation(**overrides):
    values = {
        "observation_id": "obs-001",
        "chain": "ethereum",
        "protocol_model": ProtocolModel.ACCOUNT,
        "network": "mainnet",
        "asset_id": "ETH",
        "provider": "glassnode",
        "metric_id": "addresses.active_count",
        "methodology_version": "2026-01",
        "semantic_key": "successful_tx_sender_receiver",
        "window_start": datetime(2026, 1, 1, tzinfo=UTC),
        "window_end": datetime(2026, 1, 2, tzinfo=UTC),
        "aggregation_window": "1d",
        "timezone": "UTC",
        "raw_value": Decimal("123.0"),
        "raw_unit": "addresses",
        "decimals": 0,
        "retrieved_at": datetime(2026, 1, 2, 1, tzinfo=UTC),
        "provider_computed_at": datetime(2026, 1, 2, 0, 5, tzinfo=UTC),
        "provider_published_at": datetime(2026, 1, 2, 0, 30, tzinfo=UTC),
        "status": ObservationStatus.OBSERVED,
        "freshness": FreshnessStatus.FRESH,
        "finality": FinalityStatus.FINAL,
    }
    values.update(overrides)
    return RawObservation(**values)


def normalized(**overrides):
    values = {
        "raw_observation_id": "obs-001",
        "metric_name": "active_addresses",
        "chain": "ethereum",
        "protocol_model": ProtocolModel.ACCOUNT,
        "value": Decimal("123"),
        "unit": "addresses",
        "aggregation_window": "1d",
        "timezone": "UTC",
        "denominator": "none",
        "supply_basis": "not_applicable",
        "comparability_key": "reviewed:active-addresses-v1",
        "comparability_reviewed": True,
    }
    values.update(overrides)
    return NormalizedMetric(**values)


def test_valid_observation_matches_provider_definition():
    assert validate_observation(observation(), definition()) == ()


def test_rejects_chain_protocol_provider_semantics_and_unit_mismatch():
    item = observation(
        chain="bitcoin",
        protocol_model=ProtocolModel.UTXO,
        methodology_version="old",
        semantic_key="different",
        raw_unit="wallets",
        aggregation_window="7d",
    )
    issues = validate_observation(item, definition())
    for issue in (
        "chain does not match provider definition",
        "protocol_model does not match provider definition",
        "methodology_version does not match provider definition",
        "semantic_key does not match provider definition",
        "raw_unit does not match provider definition",
        "aggregation_window does not match provider definition",
    ):
        assert issue in issues


def test_rejects_naive_timestamps_and_invalid_window():
    item = observation(
        window_start=datetime(2026, 1, 2),
        window_end=datetime(2026, 1, 1, tzinfo=UTC),
    )
    issues = validate_observation(item, definition())
    assert "window timestamps must be timezone-aware" in issues


def test_rejects_provider_timestamp_after_retrieval():
    item = observation(provider_published_at=datetime(2026, 1, 3, tzinfo=UTC))
    assert "provider_published_at cannot be later than retrieved_at" in validate_observation(item, definition())


def test_revised_observation_requires_revision_lineage():
    item = observation(status=ObservationStatus.REVISED)
    assert "revised observations require revision_id or supersedes_observation_id" in validate_observation(item, definition())


def test_rejects_self_superseding_revision():
    item = observation(status=ObservationStatus.REVISED, supersedes_observation_id="obs-001")
    assert "an observation cannot supersede itself" in validate_observation(item, definition())


def test_finality_and_freshness_are_independent_dimensions():
    stale_final = observation(freshness=FreshnessStatus.STALE, finality=FinalityStatus.FINAL)
    fresh_unfinalized = observation(freshness=FreshnessStatus.FRESH, finality=FinalityStatus.UNFINALIZED)
    assert validate_observation(stale_final, definition()) == ()
    assert validate_observation(fresh_unfinalized, definition()) == ()


def test_block_height_and_hash_must_be_paired():
    item = observation(block_height=100)
    assert "block_height and block_hash must be supplied together" in validate_observation(item, definition())


def test_point_in_time_coverage_cannot_start_after_observation():
    item = observation(pit_coverage_start=datetime(2026, 1, 2, tzinfo=UTC))
    assert "PIT coverage cannot begin after the observation window" in validate_observation(item, definition())


def test_comparison_requires_explicit_review_and_identical_contract():
    left = normalized()
    assert are_comparable(left, normalized(raw_observation_id="obs-002"))
    assert not are_comparable(left, normalized(comparability_reviewed=False))
    assert not are_comparable(left, normalized(unit="wallets"))
    assert not are_comparable(left, normalized(aggregation_window="7d"))
    assert not are_comparable(left, normalized(supply_basis="circulating"))
