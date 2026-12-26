from datetime import datetime, timezone

import pytest

from app.market.funding_provenance import (
    build_contract_snapshot,
    build_funding_source_provenance,
    canonical_json_bytes,
    canonical_json_sha256,
    raw_response_sha256,
)


def test_manifest_canonical_json_is_stable_across_key_order_and_whitespace():
    left = {"b": 2, "a": {"y": 1, "x": "é"}}
    right = {"a": {"x": "é", "y": 1}, "b": 2}
    assert canonical_json_bytes(left) == canonical_json_bytes(right)
    assert canonical_json_bytes(left).decode("utf-8") == '{"a":{"x":"é","y":1},"b":2}'
    assert canonical_json_sha256(left) == "822ebef763f66a4ad0cae7baba87f07e77da227323fc8a857750efaab6b9e9b5"
    assert canonical_json_sha256(left) == canonical_json_sha256(right)


def test_canonical_json_rejects_non_json_nan():
    with pytest.raises(ValueError):
        canonical_json_bytes({"not_a_number": float("nan")})


def test_raw_response_hash_is_over_exact_bytes():
    raw = b'{ "t": 123, "r": "0.001" }'
    assert raw_response_sha256(raw) == raw_response_sha256(raw)
    assert raw_response_sha256(raw) != raw_response_sha256(b'{"t":123,"r":"0.001"}')


def test_funding_source_provenance_is_deterministic_and_does_not_claim_authenticity():
    args = {
        "symbol": "btcusdt",
        "settlement": "USDT",
        "endpoint": "/futures/usdt/funding_rate",
        "requested_from": 1_700_000_000,
        "requested_to": 1_700_100_000,
        "fetched_at": datetime(2026, 12, 24, tzinfo=timezone.utc),
        "raw_response": b'[{"t":1700000000,"r":"0.0001"}]',
    }
    first = build_funding_source_provenance(**args)
    second = build_funding_source_provenance(**args)
    assert first == second
    assert first["symbol"] == "BTCUSDT"
    assert first["settlement"] == "usdt"
    assert first["source_id"].startswith("gateio:funding:")
    assert first["response_byte_length"] == len(args["raw_response"])
    assert first["data_authenticity_verified"] is False
    assert first["authenticity_scope"] == "response_integrity_only"


def test_funding_source_provenance_rejects_invalid_ranges():
    with pytest.raises(ValueError):
        build_funding_source_provenance(
            symbol="BTCUSDT", settlement="usdt", endpoint="/x",
            requested_from=200, requested_to=100,
            fetched_at=datetime.now(timezone.utc), raw_response=b"[]",
        )
    with pytest.raises(ValueError):
        build_funding_source_provenance(
            symbol="BTCUSDT", settlement="usdt", endpoint="/x",
            requested_from=1.5, requested_to=100,
            fetched_at=datetime.now(timezone.utc), raw_response=b"[]",
        )


def test_contract_snapshot_preserves_raw_type_without_implicit_mapping():
    snapshot = build_contract_snapshot(
        {
            "name": "BTC_USDT",
            "type": "direct",
            "quanto_multiplier": "0.0001",
            "funding_interval": 28800,
            "funding_next_apply": 1_800_000_000,
            "config_change_time": 1_799_000_000,
        },
        settlement="usdt",
        observed_at=datetime(2026, 12, 24, tzinfo=timezone.utc),
        raw_response=b'{"name":"BTC_USDT","type":"direct"}',
    )
    assert snapshot["raw_contract_type"] == "direct"
    assert snapshot["contract_type"] == "UNKNOWN"
    assert snapshot["quanto_multiplier"] == pytest.approx(0.0001)
    assert snapshot["funding_interval_seconds"] == 28800
    assert snapshot["config_change_time_utc"] == datetime.fromtimestamp(1_799_000_000, tz=timezone.utc).isoformat()
    assert snapshot["effective_from_utc"] is None
    assert snapshot["effective_to_utc"] is None
    assert snapshot["validity_basis"] == "UNKNOWN"
    assert snapshot["historical_applicability_verified"] is False
    assert snapshot["metadata_completeness"] == "COMPLETE"
    assert len(snapshot["raw_response_sha256"]) == 64


def test_contract_snapshot_keeps_unknown_fields_unknown_and_marks_partial():
    snapshot = build_contract_snapshot(
        {"name": "BTC_USDT", "type": "future", "quanto_multiplier": "0"},
        settlement="usdt",
        observed_at=datetime(2026, 12, 24, tzinfo=timezone.utc),
    )
    assert snapshot["raw_contract_type"] == "future"
    assert snapshot["contract_type"] == "UNKNOWN"
    assert snapshot["quanto_multiplier"] is None
    assert snapshot["funding_interval_seconds"] is None
    assert snapshot["effective_from_utc"] is None
    assert snapshot["metadata_completeness"] == "PARTIAL"



def test_contract_snapshot_rejects_boolean_and_float_metadata_values():
    snapshot = build_contract_snapshot(
        {
            "name": "BTC_USDT",
            "type": "direct",
            "quanto_multiplier": True,
            "funding_interval": 28800.0,
            "funding_next_apply": 1_800_000_000.0,
            "config_change_time": "1799000000",
        },
        settlement="usdt",
        observed_at=datetime(2026, 12, 24, tzinfo=timezone.utc),
    )
    assert snapshot["quanto_multiplier"] is None
    assert snapshot["funding_interval_seconds"] is None
    assert snapshot["funding_next_apply_utc"] is None
    assert snapshot["config_change_time_utc"] == datetime.fromtimestamp(1_799_000_000, timezone.utc).isoformat()
    assert snapshot["effective_from_utc"] is None
