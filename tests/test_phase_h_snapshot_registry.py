from datetime import datetime, timedelta, timezone

import pytest

from app.analysis.phase_h_manifest_builder import build_local_ohlcv_manifest
from app.analysis.snapshot_provenance import register_snapshot


def write_csv(path, rows=800):
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write("timestamp,open,high,low,close,volume\n")
        for index in range(rows):
            stamp = datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(hours=index)
            close = 100.0 + index * 0.1
            handle.write(f"{stamp.isoformat()},{close},{close+1},{close-1},{close},1000\n")


def test_manifest_uses_verified_local_registration_time_without_passing_pit_gate(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    btc = data / "BTCUSDT_1h.csv"
    eth = data / "ETHUSDT_1h.csv"
    write_csv(btc)
    write_csv(eth)
    registry = tmp_path / "snapshot_registry.jsonl"
    record = register_snapshot(
        btc, root=data, registry_path=registry, snapshot_id="btc-2025-hourly-v1",
        symbol="BTCUSDT", timeframe="1h", source="declared archive source",
        capture_tool="fixture-importer", capture_version="test-1",
    )

    manifest = build_local_ohlcv_manifest(
        data, symbols=("BTCUSDT", "ETHUSDT"), snapshot_registry_path=registry
    )
    dataset = manifest["evidence"]["dataset"]

    assert dataset["retrieved_at"] == record["registered_at_utc"]
    assert record["record_hash"] in dataset["source"]
    assert dataset["point_in_time_verified"] is False
    assert dataset["source_verification"] == "unknown"
    assert "does not prove upstream capture time" in dataset["point_in_time_method"]


def test_manifest_rejects_tampered_snapshot_registry(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    btc = data / "BTCUSDT_1h.csv"
    eth = data / "ETHUSDT_1h.csv"
    write_csv(btc)
    write_csv(eth)
    registry = tmp_path / "snapshot_registry.jsonl"
    register_snapshot(
        btc, root=data, registry_path=registry, snapshot_id="btc-2025-hourly-v1",
        symbol="BTCUSDT", timeframe="1h", source="declared archive source",
        capture_tool="fixture-importer", capture_version="test-1",
    )
    registry.write_text(registry.read_text(encoding="utf-8").replace("declared archive source", "tampered"), encoding="utf-8")

    with pytest.raises(ValueError, match="hash chain failed"):
        build_local_ohlcv_manifest(
            data, symbols=("BTCUSDT", "ETHUSDT"), snapshot_registry_path=registry
        )
