from datetime import datetime, timedelta, timezone
import json

import pytest

from app.analysis.phase_h_manifest_builder import (
    build_local_ohlcv_manifest,
    write_local_ohlcv_manifest,
)


def write_csv(path, *, rows=800, start=None, step_hours=1):
    start = start or datetime(2025, 1, 1, tzinfo=timezone.utc)
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write("timestamp,open,high,low,close,volume\n")
        for i in range(rows):
            stamp = start + timedelta(hours=i * step_hours)
            close = 100.0 + i * 0.1
            handle.write(f"{stamp.isoformat()},{close},{close+1},{close-1},{close},1000\n")


def test_builder_creates_real_fingerprints_and_never_asserts_point_in_time(tmp_path):
    write_csv(tmp_path / "BTCUSDT_1h.csv")
    write_csv(tmp_path / "ETHUSDT_1h.csv")
    manifest = build_local_ohlcv_manifest(tmp_path, symbols=("BTCUSDT", "ETHUSDT"))
    dataset = manifest["evidence"]["dataset"]
    assert dataset["row_count"] == 800
    assert len(dataset["dataset_sha256"]) == 64
    assert dataset["point_in_time_verified"] is False
    assert dataset["source_verification"] == "unknown"
    assert manifest["evidence"]["design"]["walk_forward_windows"] == 0
    assert manifest["evidence"]["design"]["holdout_untouched"] is False
    assert manifest["event_alignment"] == {"events": [], "cutoffs": []}
    assert manifest["uncertainty"]["bootstrap"]["method"] == "moving_block"
    assert manifest["advisor_bridge"]["claims"] == []


def test_builder_requires_all_explicitly_selected_local_files(tmp_path):
    write_csv(tmp_path / "BTCUSDT_1h.csv")
    with pytest.raises(FileNotFoundError, match="ETHUSDT_1h.csv"):
        build_local_ohlcv_manifest(tmp_path, symbols=("BTCUSDT", "ETHUSDT"))


def test_builder_rejects_duplicate_or_nonmonotonic_timestamps(tmp_path):
    path = tmp_path / "BTCUSDT_1h.csv"
    write_csv(path, rows=800)
    rows = path.read_text(encoding="utf-8").splitlines()
    rows[3] = rows[2]
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    write_csv(tmp_path / "ETHUSDT_1h.csv")
    with pytest.raises(ValueError, match="non-increasing"):
        build_local_ohlcv_manifest(tmp_path, symbols=("BTCUSDT", "ETHUSDT"))


def test_manifest_writer_is_atomic_and_refuses_database_paths(tmp_path):
    write_csv(tmp_path / "BTCUSDT_1h.csv")
    write_csv(tmp_path / "ETHUSDT_1h.csv")
    target = tmp_path / "phase_h_input.json"
    assert write_local_ohlcv_manifest(target, tmp_path, symbols=("BTCUSDT", "ETHUSDT")) == target
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert not target.with_name(target.name + ".tmp").exists()
    with pytest.raises(ValueError, match="dedicated JSON"):
        write_local_ohlcv_manifest(tmp_path / "atlas.db", tmp_path, symbols=("BTCUSDT", "ETHUSDT"))


def test_builder_requires_btc_when_btc_specific_outcomes_are_generated(tmp_path):
    write_csv(tmp_path / "ETHUSDT_1h.csv")
    write_csv(tmp_path / "SOLUSDT_1h.csv")
    with pytest.raises(ValueError, match="BTCUSDT must be included"):
        build_local_ohlcv_manifest(tmp_path, symbols=("ETHUSDT", "SOLUSDT"))
