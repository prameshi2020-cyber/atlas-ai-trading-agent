from datetime import datetime, timezone
import json

import pytest

from app.analysis.source_adapters.gateio_funding import capture_gateio_funding_source_batch
from app.analysis.source_vintage import load_source_vintage_registry
from app.market.funding_history import normalize_funding_rows
from app.market.funding_provenance import build_funding_source_provenance


def make_batch(*, raw=None, fetched_at=None, records_override=None, params_override=None):
    raw = raw or b'[{"t":1760000000,"r":"0.0001"}]'
    fetched_at = fetched_at or datetime.now(timezone.utc)
    params = params_override or {
        "contract": "BTC_USDT",
        "limit": 1000,
        "from": 1759990000,
        "to": 1760010000,
    }
    provenance = build_funding_source_provenance(
        symbol="BTCUSDT",
        settlement="usdt",
        endpoint="/futures/usdt/funding_rate",
        requested_from=1759990000,
        requested_to=1760010000,
        fetched_at=fetched_at,
        raw_response=raw,
    )
    records = normalize_funding_rows(
        "BTCUSDT", json.loads(raw), fetched_at=fetched_at.isoformat()
    )
    return {
        "provenance": provenance,
        "request_params": params,
        "raw_response": raw,
        "records": records if records_override is None else records_override,
    }


def test_gateio_adapter_captures_exact_raw_response_without_database_or_network(tmp_path):
    batch = make_batch()
    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"

    result = capture_gateio_funding_source_batch(
        batch, artifact_root=root, registry_path=registry
    )
    record = result["record"]
    loaded = load_source_vintage_registry(registry, artifact_root=root)

    assert len(loaded) == 1
    assert loaded[0] == record
    assert (root / record["artifact_path"]).read_bytes() == batch["raw_response"]
    assert record["provider"] == "Gate.io"
    assert record["instrument"] == "BTCUSDT"
    assert record["timeframe"] == "funding_event"
    assert record["request_fingerprint"]
    assert record["point_in_time_verified"] is False
    assert record["availability_status"] == "LOCAL_CAPTURE_OBSERVED"
    assert record["collector_fetched_at_utc"] == batch["provenance"]["fetched_at_utc"]
    assert record["collector_timestamp_status"] == "LOCAL_COLLECTOR_REPORTED_UNVERIFIED"
    assert result["source_id"] == batch["provenance"]["source_id"]
    assert result["collector_fetched_at_utc"] == batch["provenance"]["fetched_at_utc"]
    assert result["database_access"] == "none"
    assert result["network_access"] == "none"
    assert not list(tmp_path.rglob("*.sqlite"))


def test_gateio_adapter_is_idempotent_for_identical_source_batch(tmp_path):
    batch = make_batch()
    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"

    first = capture_gateio_funding_source_batch(batch, artifact_root=root, registry_path=registry)
    second = capture_gateio_funding_source_batch(batch, artifact_root=root, registry_path=registry)

    assert first["record"] == second["record"]
    assert len(load_source_vintage_registry(registry, artifact_root=root)) == 1


def test_gateio_adapter_appends_changed_response_as_revision_of_same_query(tmp_path):
    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"
    first_batch = make_batch()
    first = capture_gateio_funding_source_batch(
        first_batch, artifact_root=root, registry_path=registry
    )

    second_time = datetime.now(timezone.utc)
    second_batch = make_batch(
        raw=b'[ { "t": 1760000000, "r": "0.0002" } ]',
        fetched_at=second_time,
    )
    second = capture_gateio_funding_source_batch(
        second_batch, artifact_root=root, registry_path=registry
    )
    records = load_source_vintage_registry(registry, artifact_root=root)

    assert len(records) == 2
    assert second["record"]["logical_record_id"] == first["record"]["logical_record_id"]
    assert second["record"]["revision_of"] == first["record"]["version_id"]
    assert second["record"]["version_id"] != first["record"]["version_id"]
    assert second["record"]["sha256"] != first["record"]["sha256"]


def test_gateio_adapter_rejects_response_bytes_that_do_not_match_provenance(tmp_path):
    batch = make_batch()
    batch["raw_response"] += b" "
    with pytest.raises(ValueError, match="provenance metadata does not match"):
        capture_gateio_funding_source_batch(
            batch, artifact_root=tmp_path / "objects", registry_path=tmp_path / "vintages.jsonl"
        )


def test_gateio_adapter_rejects_normalized_records_that_do_not_match_raw_bytes(tmp_path):
    batch = make_batch(records_override=[])
    with pytest.raises(ValueError, match="normalized records do not match"):
        capture_gateio_funding_source_batch(
            batch, artifact_root=tmp_path / "objects", registry_path=tmp_path / "vintages.jsonl"
        )


def test_gateio_adapter_rejects_request_parameters_that_conflict_with_provenance(tmp_path):
    batch = make_batch(params_override={
        "contract": "ETH_USDT",
        "limit": 1000,
        "from": 1759990000,
        "to": 1760010000,
    })
    with pytest.raises(ValueError, match="request contract"):
        capture_gateio_funding_source_batch(
            batch, artifact_root=tmp_path / "objects", registry_path=tmp_path / "vintages.jsonl"
        )


def test_gateio_adapter_rejects_naive_collector_timestamp(tmp_path):
    batch = make_batch()
    batch["provenance"]["fetched_at_utc"] = "2026-12-27T12:00:00"
    with pytest.raises(ValueError, match="timezone offset"):
        capture_gateio_funding_source_batch(
            batch, artifact_root=tmp_path / "objects", registry_path=tmp_path / "vintages.jsonl"
        )


def test_gateio_adapter_rejects_non_gateio_or_authenticity_claims(tmp_path):
    batch = make_batch()
    batch["provenance"]["data_authenticity_verified"] = True
    with pytest.raises(ValueError, match="authenticity must remain unverified"):
        capture_gateio_funding_source_batch(
            batch, artifact_root=tmp_path / "objects", registry_path=tmp_path / "vintages.jsonl"
        )



def test_phase_f_opt_in_collector_batch_flows_into_phase_j_without_live_network(
    tmp_path, monkeypatch
):
    import asyncio
    import app.market.funding_history as funding_module

    raw = b'[{"t":1760000000,"r":"0.0001"}]'

    class Response:
        content = raw

        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, endpoint, *, params):
            assert endpoint == "/futures/usdt/funding_rate"
            assert params == {
                "contract": "BTC_USDT",
                "limit": 1000,
                "from": 1759990000,
                "to": 1760010000,
            }
            return Response()

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(funding_module.httpx, "AsyncClient", lambda **kwargs: FakeClient(**kwargs))
    monkeypatch.setattr(funding_module.asyncio, "sleep", no_sleep)

    payload = asyncio.run(funding_module.collect_funding_history(
        ("BTCUSDT",),
        from_timestamp=1759990000,
        to_timestamp=1760010000,
        include_provenance=True,
    ))
    assert payload["errors"] == {}
    assert len(payload["source_batches"]) == 1
    batch = payload["source_batches"][0]

    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"
    captured = capture_gateio_funding_source_batch(
        batch, artifact_root=root, registry_path=registry
    )
    record = captured["record"]

    assert (root / record["artifact_path"]).read_bytes() == raw
    assert record["collector_fetched_at_utc"] == batch["provenance"]["fetched_at_utc"]
    assert record["first_seen_at_utc"] >= record["collector_fetched_at_utc"]
    assert record["point_in_time_verified"] is False
    assert len(load_source_vintage_registry(registry, artifact_root=root)) == 1
    assert not list(tmp_path.rglob("*.sqlite"))



def test_gateio_adapter_concurrent_revisions_chain_atomically(tmp_path):
    import threading
    import time

    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"
    worker_count = 3
    batches = [
        make_batch(
            raw=json.dumps([{"t": 1760000000, "r": f"0.000{idx + 1}"}]).encode("utf-8"),
            fetched_at=datetime.now(timezone.utc),
        )
        for idx in range(worker_count)
    ]

    barrier = threading.Barrier(worker_count)
    errors = []

    def worker(idx, batch):
        try:
            barrier.wait(timeout=10)
            time.sleep(0.005 * idx)
            capture_gateio_funding_source_batch(
                batch, artifact_root=root, registry_path=registry
            )
        except Exception as exc:  # pragma: no cover - asserted empty below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i, b)) for i, b in enumerate(batches)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    loaded = load_source_vintage_registry(registry, artifact_root=root)
    assert len(loaded) == worker_count
    assert loaded[0]["revision_of"] is None
    for prev, curr in zip(loaded, loaded[1:]):
        assert curr["logical_record_id"] == prev["logical_record_id"]
        assert curr["revision_of"] == prev["version_id"]


def test_gateio_adapter_rejects_bool_limit_and_tampered_existing_artifact(tmp_path):
    batch = make_batch(params_override={
        "contract": "BTC_USDT",
        "limit": True,
        "from": 1759990000,
        "to": 1760010000,
    })
    with pytest.raises(ValueError, match="request limit"):
        capture_gateio_funding_source_batch(
            batch, artifact_root=tmp_path / "objects", registry_path=tmp_path / "vintages.jsonl"
        )

    good_batch = make_batch()
    root, registry = tmp_path / "objects", tmp_path / "vintages.jsonl"
    captured = capture_gateio_funding_source_batch(
        good_batch, artifact_root=root, registry_path=registry
    )
    (root / captured["record"]["artifact_path"]).write_bytes(b"tampered")
    with pytest.raises(ValueError, match="artifact integrity failed"):
        capture_gateio_funding_source_batch(
            good_batch, artifact_root=root, registry_path=registry
        )
