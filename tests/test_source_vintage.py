from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from app.analysis import source_vintage
from app.analysis.source_vintage import (
    capture_source_vintage,
    load_source_vintage_registry,
    resolve_source_vintage_as_of,
)


def capture(source, root, registry, *, logical="btc-1h-2025-01-01", revision_of=None,
            published=None, request="params-v1"):
    return capture_source_vintage(
        source, logical_record_id=logical, provider="ExampleFeed",
        source_endpoint="/v1/ohlcv", instrument="BTCUSDT", timeframe="1h",
        retrieval_tool="atlas-import", retrieval_version="1.0",
        request_fingerprint=request, published_at_utc=published,
        revision_of=revision_of, artifact_root=root, registry_path=registry,
    )


def test_capture_assigns_observation_time_and_content_addressed_artifact(tmp_path):
    source = tmp_path / "response.json"
    source.write_bytes(b'{"close":100}')
    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"

    record = capture(source, root, registry)
    assert record["first_seen_at_utc"].endswith("+00:00")
    assert record["availability_status"] == "LOCAL_CAPTURE_OBSERVED"
    assert record["point_in_time_verified"] is False
    assert record["publication_timestamp_status"] == "NOT_PROVIDED"
    assert (root / record["artifact_path"]).read_bytes() == source.read_bytes()
    assert "captured_at_utc" not in record


def test_provider_publication_timestamp_is_only_an_unverified_claim(tmp_path):
    source = tmp_path / "response.json"
    source.write_text('{"x":1}', encoding="utf-8")
    record = capture(source, tmp_path / "objects", tmp_path / "vintages.jsonl",
                     published="2024-01-01T00:00:00Z")
    assert record["published_at_utc"] == "2024-01-01T00:00:00+00:00"
    assert record["publication_timestamp_status"] == "PROVIDER_DECLARED_UNVERIFIED"
    assert record["first_seen_at_utc"] != record["published_at_utc"]
    assert record["point_in_time_verified"] is False


def test_as_of_resolver_excludes_future_revision_and_selects_latest_eligible(tmp_path):
    source = tmp_path / "response.json"
    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"
    source.write_text('{"close":100}', encoding="utf-8")
    first = capture(source, root, registry)
    source.write_text('{"close":101}', encoding="utf-8")
    second = capture(source, root, registry, revision_of=first["version_id"])

    records = load_source_vintage_registry(registry, artifact_root=root)
    before_second = (datetime.fromisoformat(second["first_seen_at_utc"]) -
                     timedelta(microseconds=1)).isoformat()
    assert resolve_source_vintage_as_of(
        records, logical_record_id=first["logical_record_id"],
        decision_cutoff_utc=before_second,
    )["version_id"] == first["version_id"]
    assert resolve_source_vintage_as_of(
        records, logical_record_id=first["logical_record_id"],
        decision_cutoff_utc=second["first_seen_at_utc"],
    )["version_id"] == second["version_id"]


def test_as_of_returns_none_when_no_version_was_observed_by_cutoff(tmp_path):
    source = tmp_path / "response.json"
    source.write_text("data", encoding="utf-8")
    record = capture(source, tmp_path / "objects", tmp_path / "vintages.jsonl")
    records = load_source_vintage_registry(
        tmp_path / "vintages.jsonl", artifact_root=tmp_path / "objects"
    )
    cutoff = (datetime.fromisoformat(record["first_seen_at_utc"]) -
              timedelta(seconds=1)).isoformat()
    assert resolve_source_vintage_as_of(
        records, logical_record_id=record["logical_record_id"],
        decision_cutoff_utc=cutoff,
    ) is None


def test_revisions_must_extend_latest_version(tmp_path):
    source = tmp_path / "response.json"
    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"
    source.write_text("v1", encoding="utf-8")
    first = capture(source, root, registry)
    source.write_text("v2", encoding="utf-8")
    with pytest.raises(ValueError, match="revision_of must equal"):
        capture(source, root, registry)
    second = capture(source, root, registry, revision_of=first["version_id"])
    source.write_text("v3", encoding="utf-8")
    with pytest.raises(ValueError, match="revision_of must equal"):
        capture(source, root, registry, revision_of=first["version_id"])
    third = capture(source, root, registry, revision_of=second["version_id"])
    assert third["revision_of"] == second["version_id"]


def test_identical_capture_is_idempotent(tmp_path):
    source = tmp_path / "response.json"
    source.write_text("same", encoding="utf-8")
    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"
    first = capture(source, root, registry)
    second = capture(source, root, registry)
    assert first == second
    assert len(load_source_vintage_registry(registry, artifact_root=root)) == 1


def test_registry_chain_tampering_fails_closed(tmp_path):
    source = tmp_path / "response.json"
    source.write_text("data", encoding="utf-8")
    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"
    capture(source, root, registry)
    payload = json.loads(registry.read_text(encoding="utf-8"))
    payload["provider"] = "rewritten"
    registry.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="hash chain failed"):
        load_source_vintage_registry(registry, artifact_root=root)


def test_artifact_tampering_fails_closed(tmp_path):
    source = tmp_path / "response.json"
    source.write_text("data", encoding="utf-8")
    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"
    record = capture(source, root, registry)
    (root / record["artifact_path"]).write_text("changed", encoding="utf-8")
    with pytest.raises(ValueError, match="artifact integrity failed"):
        load_source_vintage_registry(registry, artifact_root=root)


def test_missing_artifact_fails_closed(tmp_path):
    source = tmp_path / "response.json"
    source.write_text("data", encoding="utf-8")
    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"
    capture(source, root, registry)
    (root / "objects").joinpath(next((root / "objects").iterdir()).name).unlink()
    with pytest.raises(ValueError, match="artifact is missing"):
        load_source_vintage_registry(registry, artifact_root=root)


def test_naive_cutoff_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="timezone offset"):
        resolve_source_vintage_as_of(
            [], logical_record_id="x", decision_cutoff_utc="2025-01-01T00:00:00"
        )


def test_equivalent_non_utc_cutoff_selects_same_version(tmp_path):
    source = tmp_path / "response.json"
    source.write_text("payload", encoding="utf-8")
    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"
    record = capture(source, root, registry)
    observed = datetime.fromisoformat(record["first_seen_at_utc"])
    utc_cutoff = observed.isoformat()
    offset_cutoff = observed.astimezone(timezone(timedelta(hours=2))).isoformat()
    assert resolve_source_vintage_as_of(
        [record], logical_record_id=record["logical_record_id"],
        decision_cutoff_utc=utc_cutoff,
    )["version_id"] == record["version_id"]
    assert resolve_source_vintage_as_of(
        [record], logical_record_id=record["logical_record_id"],
        decision_cutoff_utc=offset_cutoff,
    )["version_id"] == record["version_id"]


def test_as_of_rejects_duplicate_timestamps_anywhere_in_eligible_history():
    records = [
        {"logical_record_id": "x", "first_seen_at_utc": "2025-01-01T00:00:00+00:00", "version_id": "a"},
        {"logical_record_id": "x", "first_seen_at_utc": "2025-01-01T00:00:00Z", "version_id": "b"},
        {"logical_record_id": "x", "first_seen_at_utc": "2025-01-02T00:00:00+00:00", "version_id": "c"},
    ]
    with pytest.raises(ValueError, match="ambiguous source-vintage"):
        resolve_source_vintage_as_of(
            records, logical_record_id="x", decision_cutoff_utc="2025-01-03T00:00:00Z"
        )


def test_clock_validation_happens_before_new_artifact_is_persisted(tmp_path, monkeypatch):
    source = tmp_path / "response.json"
    source.write_text("first", encoding="utf-8")
    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"
    first = capture(source, root, registry)
    existing_objects = set((root / "objects").glob("*.bin"))

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(first["first_seen_at_utc"])

    monkeypatch.setattr(source_vintage, "datetime", FrozenDateTime)
    source.write_text("second", encoding="utf-8")
    with pytest.raises(ValueError, match="system clock did not advance"):
        capture(source, root, registry, revision_of=first["version_id"])
    assert set((root / "objects").glob("*.bin")) == existing_objects


def test_source_vintage_registry_rejects_database_path(tmp_path):
    with pytest.raises(ValueError, match="dedicated .jsonl"):
        load_source_vintage_registry(tmp_path / "atlas.db")


def test_registry_requires_newline_terminated_nonblank_records(tmp_path):
    source = tmp_path / "response.json"
    source.write_text("data", encoding="utf-8")
    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"
    capture(source, root, registry)
    complete = registry.read_bytes()
    registry.write_bytes(complete.rstrip(b"\n"))
    with pytest.raises(ValueError, match="incomplete record"):
        load_source_vintage_registry(registry, artifact_root=root)
    registry.write_bytes(complete + b"\n")
    with pytest.raises(ValueError, match="blank line"):
        load_source_vintage_registry(registry, artifact_root=root)


def test_capture_cli_help_smoke():
    script = Path(__file__).resolve().parents[1] / "scripts" / "capture_source_vintage.py"
    result = subprocess.run(
        [sys.executable, str(script), "--help"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0
    assert "--logical-record-id" in result.stdout
    assert "--artifact-root" in result.stdout


def test_capture_rejects_symlink_escape_from_artifact_root(tmp_path):
    source = tmp_path / "response.json"
    source.write_text("payload", encoding="utf-8")
    root = tmp_path / "artifact-root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (root / "objects").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks are unavailable on this Windows configuration")
    with pytest.raises(ValueError, match="escapes artifact root"):
        capture(source, root, tmp_path / "vintages.jsonl")
    assert list(outside.iterdir()) == []


def test_registry_requires_timezone_aware_provider_timestamp(tmp_path):
    source = tmp_path / "response.json"
    source.write_text("data", encoding="utf-8")
    with pytest.raises(ValueError, match="timezone offset"):
        capture(source, tmp_path / "objects", tmp_path / "vintages.jsonl",
                published="2025-01-01T00:00:00")



def _rehash_record(record):
    body = {key: value for key, value in record.items() if key != "record_hash"}
    record["record_hash"] = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    ).hexdigest()


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda record: record.update(record_version=2), "unsupported record_version"),
        (lambda record: record.update(version_id="sv-" + "0" * 24), "does not match immutable identity"),
        (lambda record: record.update(point_in_time_verified=True), "must remain false"),
        (lambda record: record.update(availability_status="HISTORICAL_VERIFIED"), "availability_status"),
        (lambda record: record.update(artifact_path="../outside.bin"), "artifact path does not match"),
        (lambda record: record.update(size_bytes=-1), "size_bytes"),
        (lambda record: record.pop("request_fingerprint"), "missing fields"),
        (lambda record: record.update(publication_timestamp_status="VERIFIED"), "publication timestamp status mismatch"),
    ],
)
def test_source_vintage_loader_rejects_invalid_schema_and_false_provenance_claims(
    tmp_path, mutation, message
):
    source = tmp_path / "response.json"
    source.write_text('{"close":100}', encoding="utf-8")
    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"
    capture(source, root, registry)
    record = json.loads(registry.read_text(encoding="utf-8"))
    mutation(record)
    _rehash_record(record)
    registry.write_text(json.dumps(record, separators=(",", ":")) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_source_vintage_registry(registry, artifact_root=root)



def test_collector_fetched_time_is_preserved_but_never_used_for_as_of(tmp_path):
    source = tmp_path / "response.json"
    source.write_text('{"close":100}', encoding="utf-8")
    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"
    fetched_at = datetime.now(timezone.utc) - timedelta(seconds=2)
    record = capture_source_vintage(
        source,
        logical_record_id="btc-1h-collector-time",
        provider="ExampleFeed",
        source_endpoint="/v1/ohlcv",
        instrument="BTCUSDT",
        timeframe="1h",
        retrieval_tool="atlas-test",
        retrieval_version="1",
        request_fingerprint="request-v1",
        collector_fetched_at_utc=fetched_at.isoformat(),
        artifact_root=root,
        registry_path=registry,
    )
    records = load_source_vintage_registry(registry, artifact_root=root)
    assert record["collector_fetched_at_utc"] == fetched_at.isoformat()
    assert record["collector_timestamp_status"] == "LOCAL_COLLECTOR_REPORTED_UNVERIFIED"
    assert datetime.fromisoformat(record["first_seen_at_utc"]) > fetched_at
    between_fetch_and_capture = (fetched_at + timedelta(seconds=1)).isoformat()
    assert resolve_source_vintage_as_of(
        records, logical_record_id=record["logical_record_id"],
        decision_cutoff_utc=between_fetch_and_capture,
    ) is None
    assert resolve_source_vintage_as_of(
        records, logical_record_id=record["logical_record_id"],
        decision_cutoff_utc=record["first_seen_at_utc"],
    )["version_id"] == record["version_id"]


def test_collector_fetched_time_cannot_be_future_dated(tmp_path):
    source = tmp_path / "response.json"
    source.write_text("data", encoding="utf-8")
    with pytest.raises(ValueError, match="cannot be in the future"):
        capture_source_vintage(
            source,
            logical_record_id="future-collector-time",
            provider="ExampleFeed",
            source_endpoint="/v1/data",
            instrument="BTCUSDT",
            timeframe="1h",
            retrieval_tool="atlas-test",
            retrieval_version="1",
            request_fingerprint="request-v1",
            collector_fetched_at_utc=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            artifact_root=tmp_path / "objects",
            registry_path=tmp_path / "vintages.jsonl",
        )



def test_revision_of_latest_links_atomically_and_rejects_mutual_exclusion(tmp_path):
    source = tmp_path / "response.json"
    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"
    source.write_text('{"v":1}', encoding="utf-8")
    first = capture_source_vintage(
        source, logical_record_id="atomic-series", provider="ExampleFeed",
        source_endpoint="/v1/ohlcv", instrument="BTCUSDT", timeframe="1h",
        retrieval_tool="atlas-test", retrieval_version="1",
        request_fingerprint="req-1", revision_of_latest=True,
        artifact_root=root, registry_path=registry,
    )
    assert first["revision_of"] is None

    source.write_text('{"v":2}', encoding="utf-8")
    second = capture_source_vintage(
        source, logical_record_id="atomic-series", provider="ExampleFeed",
        source_endpoint="/v1/ohlcv", instrument="BTCUSDT", timeframe="1h",
        retrieval_tool="atlas-test", retrieval_version="1",
        request_fingerprint="req-1", revision_of_latest=True,
        artifact_root=root, registry_path=registry,
    )
    assert second["revision_of"] == first["version_id"]

    with pytest.raises(ValueError, match="mutually exclusive"):
        capture_source_vintage(
            source, logical_record_id="atomic-series", provider="ExampleFeed",
            source_endpoint="/v1/ohlcv", instrument="BTCUSDT", timeframe="1h",
            retrieval_tool="atlas-test", retrieval_version="1",
            request_fingerprint="req-1", revision_of=second["version_id"],
            revision_of_latest=True, artifact_root=root, registry_path=registry,
        )

    with pytest.raises(ValueError, match="boolean"):
        capture_source_vintage(
            source, logical_record_id="atomic-series", provider="ExampleFeed",
            source_endpoint="/v1/ohlcv", instrument="BTCUSDT", timeframe="1h",
            retrieval_tool="atlas-test", retrieval_version="1",
            request_fingerprint="req-1", revision_of_latest=1,  # type: ignore[arg-type]
            artifact_root=root, registry_path=registry,
        )


def test_source_vintage_registry_rejects_market_feed_sqlite(tmp_path):
    with pytest.raises(ValueError, match="dedicated .jsonl"):
        load_source_vintage_registry(tmp_path / "market_feed.sqlite")


def test_concurrent_captures_with_revision_of_latest_are_serialized(tmp_path):
    import threading
    import time

    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"
    worker_count = 4
    sources = []
    for idx in range(worker_count):
        src = tmp_path / f"payload-{idx}.json"
        src.write_text(json.dumps({"seq": idx}), encoding="utf-8")
        sources.append(src)

    barrier = threading.Barrier(worker_count)
    errors = []
    results = []
    results_lock = threading.Lock()

    def worker(idx, src):
        try:
            barrier.wait(timeout=10)
            time.sleep(0.005 * idx)
            rec = capture_source_vintage(
                src, logical_record_id="concurrent-atomic", provider="ExampleFeed",
                source_endpoint="/v1/ohlcv", instrument="BTCUSDT", timeframe="1h",
                retrieval_tool="atlas-test", retrieval_version="1",
                request_fingerprint="req-concurrent", revision_of_latest=True,
                artifact_root=root, registry_path=registry,
            )
            with results_lock:
                results.append(rec)
        except Exception as exc:  # pragma: no cover - asserted empty below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i, s)) for i, s in enumerate(sources)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert len(results) == worker_count
    loaded = load_source_vintage_registry(registry, artifact_root=root)
    assert len(loaded) == worker_count
    assert loaded[0]["revision_of"] is None
    for prev, curr in zip(loaded, loaded[1:]):
        assert curr["revision_of"] == prev["version_id"]
