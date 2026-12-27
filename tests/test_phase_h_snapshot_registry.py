from datetime import datetime, timedelta, timezone
from datetime import datetime, timedelta, timezone
from pathlib import Path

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



def test_manifest_matches_registry_provenance_for_every_selected_symbol(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    symbols = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "PAXGUSDT")
    registry = tmp_path / "snapshot_registry.jsonl"
    registered = {}
    for symbol in symbols:
        source = data / f"{symbol}_1h.csv"
        write_csv(source)
        registered[symbol] = register_snapshot(
            source, root=data, registry_path=registry, snapshot_id=f"{symbol.lower()}-2025-hourly-v1",
            symbol=symbol, timeframe="1h", source="declared archive source",
            capture_tool="fixture-importer", capture_version="test-1",
        )

    manifest = build_local_ohlcv_manifest(
        data, symbols=symbols, snapshot_registry_path=registry
    )
    history = manifest["comparability"]["price_history"]
    for symbol in symbols:
        provenance = history[symbol]["snapshot_provenance"]
        assert provenance["status"] == "REGISTERED_LOCAL_OBSERVATION"
        assert provenance["snapshot_id"] == registered[symbol]["snapshot_id"]
        assert provenance["record_hash"] == registered[symbol]["record_hash"]
        assert provenance["point_in_time_verified"] is False
    assert manifest["evidence"]["dataset"]["dataset_sha256"] == registered["BTCUSDT"]["sha256"]
    assert manifest["evidence"]["dataset"]["point_in_time_verified"] is False


def test_manifest_reads_each_source_csv_once_for_hash_and_metadata(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    symbols = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "PAXGUSDT")
    for symbol in symbols:
        write_csv(data / f"{symbol}_1h.csv")

    original_read_bytes = Path.read_bytes
    reads = {}

    def counted_read_bytes(path):
        if path.parent == data and path.suffix.lower() == ".csv":
            reads[path.name] = reads.get(path.name, 0) + 1
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", counted_read_bytes)
    build_local_ohlcv_manifest(data, symbols=symbols)
    assert reads == {f"{symbol}_1h.csv": 1 for symbol in symbols}
