from datetime import datetime, timedelta, timezone
import json

import pytest

from app.analysis.snapshot_provenance import (
    find_registered_snapshot,
    load_snapshot_registry,
    register_snapshot,
)


def write_csv(path, rows=5):
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write("timestamp,open,high,low,close,volume\n")
        for index in range(rows):
            stamp = datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(hours=index)
            handle.write(f"{stamp.isoformat()},1,2,0.5,1.5,10\n")


def register(path, root, registry, snapshot_id="btc-hourly-001"):
    return register_snapshot(
        path, root=root, registry_path=registry, snapshot_id=snapshot_id,
        symbol="BTCUSDT", timeframe="1h", source="declared local archive",
        capture_tool="manual-import", capture_version="1.0",
    )


def test_register_records_local_observation_and_hash_chain(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    source = root / "BTCUSDT_1h.csv"
    registry = tmp_path / "registry.jsonl"
    write_csv(source)

    record = register(source, root, registry)
    records = load_snapshot_registry(registry)

    assert len(records) == 1
    assert record["relative_path"] == "BTCUSDT_1h.csv"
    assert record["row_count"] == 5
    assert len(record["schema_sha256"]) == 64
    assert record["registered_at_utc"].endswith("+00:00")
    assert record["previous_record_hash"] == "0" * 64
    assert record["record_hash"] == records[0]["record_hash"]
    assert "captured_at_utc" not in record


def test_duplicate_registration_is_idempotent_but_changed_bytes_rejected(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    source = root / "BTCUSDT_1h.csv"
    registry = tmp_path / "registry.jsonl"
    write_csv(source)

    first = register(source, root, registry)
    second = register(source, root, registry)
    assert second == first
    write_csv(source, rows=6)
    with pytest.raises(ValueError, match="already exists"):
        register(source, root, registry)


def test_hash_chain_detects_record_tampering(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    source = root / "BTCUSDT_1h.csv"
    registry = tmp_path / "registry.jsonl"
    write_csv(source)
    register(source, root, registry)

    payload = json.loads(registry.read_text(encoding="utf-8"))
    payload["source"] = "rewritten"
    registry.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="hash chain failed"):
        load_snapshot_registry(registry)


def test_partial_or_malformed_registry_fails_closed(tmp_path):
    registry = tmp_path / "registry.jsonl"
    registry.write_text("{partial\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid JSON"):
        load_snapshot_registry(registry)


def test_snapshot_must_be_inside_root_and_registry_must_be_jsonl(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    outside = tmp_path / "outside.csv"
    write_csv(outside)
    with pytest.raises(ValueError, match="inside the declared data root"):
        register(outside, root, tmp_path / "registry.jsonl")
    with pytest.raises(ValueError, match="dedicated .jsonl"):
        load_snapshot_registry(tmp_path / "atlas.db")


def test_registry_lookup_requires_exact_path_symbol_timeframe_and_hash(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    source = root / "BTCUSDT_1h.csv"
    registry = tmp_path / "registry.jsonl"
    write_csv(source)
    record = register(source, root, registry)
    records = load_snapshot_registry(registry)

    match = find_registered_snapshot(
        records, relative_path="BTCUSDT_1h.csv", symbol="BTCUSDT",
        timeframe="1h", sha256=record["sha256"], size_bytes=record["size_bytes"],
    )
    assert match == record
    assert find_registered_snapshot(
        records, relative_path="BTCUSDT_1h.csv", symbol="ETHUSDT",
        timeframe="1h", sha256=record["sha256"], size_bytes=record["size_bytes"],
    ) is None


def test_registry_rejects_unterminated_tail_record(tmp_path):
    registry = tmp_path / "registry.jsonl"
    registry.write_bytes(b'{"record_version":1}')
    with pytest.raises(ValueError, match="incomplete record"):
        load_snapshot_registry(registry)



@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("open", "", "non-empty"),
        ("high", "not-a-number", "numeric"),
        ("low", "NaN", "finite"),
        ("close", "Infinity", "finite"),
        ("volume", "-Infinity", "finite"),
    ],
)
def test_registration_rejects_empty_nonnumeric_and_nonfinite_ohlcv(tmp_path, field, value, message):
    root = tmp_path / "data"
    root.mkdir()
    source = root / "BTCUSDT_1h.csv"
    values = {"open": "1", "high": "2", "low": "0.5", "close": "1.5", "volume": "10"}
    values[field] = value
    source.write_text(
        "timestamp,open,high,low,close,volume\n"
        f"2025-01-01T00:00:00+00:00,{values['open']},{values['high']},"
        f"{values['low']},{values['close']},{values['volume']}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=message):
        register(source, root, tmp_path / "registry.jsonl")


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda record: record.update(record_version=2), "record_version"),
        (lambda record: record.update(sha256="z" * 64), "sha256"),
        (lambda record: record.update(size_bytes=-1), "size_bytes"),
        (lambda record: record.update(size_bytes=True), "size_bytes"),
        (lambda record: record.update(row_count=0), "row_count"),
        (lambda record: record.pop("capture_version"), "missing immutable fields"),
    ],
)
def test_registry_rejects_invalid_record_schema_and_metadata(tmp_path, mutation, message):
    root = tmp_path / "data"
    root.mkdir()
    source = root / "BTCUSDT_1h.csv"
    registry = tmp_path / "registry.jsonl"
    write_csv(source)
    register(source, root, registry)
    record = json.loads(registry.read_text(encoding="utf-8"))
    mutation(record)
    registry.write_text(json.dumps(record) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_snapshot_registry(registry)
