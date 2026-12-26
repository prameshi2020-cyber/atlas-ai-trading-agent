import asyncio
import sqlite3

from app.market.funding_history import (
    collect_funding_history,
    fetch_symbol,
    funding_time_windows,
    load_funding_history,
    normalize_funding_rows,
    write_funding_history,
)


def test_normalize_funding_rows_validates_and_deduplicates():
    rows = normalize_funding_rows("btcusdt", [
        {"t": 1760000000, "r": "0.0001"},
        {"t": 1760000000, "r": "0.0002"},
        {"t": 1760003600, "r": "-0.0002"},
        {"t": "bad", "r": "0.0001"},
        {"t": 1760007200, "r": "nan"},
        {"t": 1760010800, "r": "0.5"},
        None,
    ], fetched_at="2026-12-23T00:00:00+00:00")
    assert len(rows) == 2
    assert rows[0]["symbol"] == "BTCUSDT"
    assert rows[0]["funding_rate"] == 0.0001
    assert rows[1]["funding_rate"] == -0.0002


def test_funding_history_writer_is_idempotent_and_reader_is_readonly(tmp_path):
    path = tmp_path / "funding.sqlite"
    payload = {
        "generated_at": "2026-12-23T00:00:00+00:00",
        "records": [
            {"symbol": "BTCUSDT", "timestamp": 1760000000, "funding_rate": 0.0001},
            {"symbol": "BTCUSDT", "timestamp": 1760028800, "funding_rate": -0.0002},
            {"symbol": "ETHUSDT", "timestamp": 1760000000, "funding_rate": 0.0003},
        ],
    }
    first = write_funding_history(payload, path)
    second = write_funding_history(payload, path)
    assert first["inserted"] == 3
    assert second["inserted"] == 0
    history, quality = load_funding_history(path, ("BTCUSDT", "ETHUSDT", "SOLUSDT"))
    assert quality["status"] == "PARTIAL"
    assert quality["symbols"] == {"BTCUSDT": 2, "ETHUSDT": 1, "SOLUSDT": 0}
    assert history["BTCUSDT"][0][0].timestamp() == 1760000000
    assert history["BTCUSDT"][1][1] == -0.0002
    assert quality["ranges"]["BTCUSDT"]["median_interval_seconds"] == 28800
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT COUNT(*) FROM funding_rates").fetchone()[0] == 3
    conn.close()


def test_funding_coverage_flags_incomplete_early_and_late_windows():
    from app.market.funding_history import assess_funding_coverage
    quality = {
        "status": "HEALTHY", "rows": 4,
        "symbols": {"BTCUSDT": 4},
        "ranges": {"BTCUSDT": {
            "first_timestamp": 1760000000,
            "last_timestamp": 1760086400,
            "median_interval_seconds": 28800,
        }},
    }
    complete = assess_funding_coverage(quality, ("BTCUSDT",),
        "2025-10-09T08:53:20Z", "2025-10-10T08:53:20Z")
    assert complete["status"] == "HEALTHY"
    partial = assess_funding_coverage(quality, ("BTCUSDT",),
        "2025-10-08T00:00:00Z", "2025-10-11T00:00:00Z")
    assert partial["status"] == "PARTIAL"
    assert partial["coverage_incomplete_symbols"] == ["BTCUSDT"]


def test_missing_funding_database_is_explicit(tmp_path):
    history, quality = load_funding_history(tmp_path / "missing.sqlite")
    assert history == {}
    assert quality == {"status": "MISSING", "rows": 0, "symbols": {}}



def test_fetch_symbol_requests_explicit_historical_window():
    captured = {}

    class Response:
        content = b'[{"t":1760000000,"r":"0.0001"}]'

        def raise_for_status(self):
            return None

        def json(self):
            return [{"t": 1760000000, "r": "0.0001"}]

    class Client:
        async def get(self, path, *, params):
            captured["path"] = path
            captured["params"] = params
            return Response()

    rows = asyncio.run(fetch_symbol(
        Client(), "BTCUSDT", from_timestamp=1759000000, to_timestamp=1761000000
    ))
    assert captured["path"] == "/futures/usdt/funding_rate"
    assert captured["params"] == {
        "contract": "BTC_USDT", "limit": 1000,
        "from": 1759000000, "to": 1761000000,
    }
    assert len(rows) == 1


def test_funding_time_windows_are_contiguous_and_bounded():
    start = 1760000000
    end = start + 365 * 86400
    windows = funding_time_windows(start, end)
    assert windows[0][0] == start
    assert windows[-1][1] == end
    assert all(0 < hi - lo + 1 <= 30 * 86400 for lo, hi in windows)
    assert all(windows[i][1] + 1 == windows[i + 1][0] for i in range(len(windows) - 1))


def test_funding_time_windows_reject_invalid_ranges():
    import pytest
    with pytest.raises(ValueError):
        funding_time_windows(0, 100)
    with pytest.raises(ValueError):
        funding_time_windows(200, 100)


def test_collect_funding_history_paginates_long_range(monkeypatch):
    import app.market.funding_history as module
    calls = []

    async def fake_fetch(client, symbol, *, limit=1000, from_timestamp=None, to_timestamp=None):
        calls.append((from_timestamp, to_timestamp))
        return [{
            "symbol": symbol,
            "timestamp": from_timestamp,
            "funding_rate": 0.0001,
            "fetched_at": "2026-12-24T00:00:00+00:00",
        }]

    monkeypatch.setattr(module, "fetch_symbol", fake_fetch)
    payload = asyncio.run(collect_funding_history(
        ("BTCUSDT",), from_timestamp=1760000000, to_timestamp=1760000000 + 200 * 86400
    ))
    assert len(calls) == 7
    assert len(payload["records"]) == 7
    assert payload["errors"] == {}


def test_funding_time_windows_reject_non_integer_inputs():
    import pytest
    with pytest.raises(ValueError):
        funding_time_windows(100.5, 200)
    with pytest.raises(ValueError):
        funding_time_windows(True, 200)


def test_fetch_symbol_with_provenance_hashes_exact_response_bytes():
    from app.market.funding_history import fetch_symbol_with_provenance
    from app.market.funding_provenance import raw_response_sha256

    raw = b'[ { "t": 1760000000, "r": "0.0001" } ]'

    class Response:
        content = raw

        def raise_for_status(self):
            return None

    class Client:
        async def get(self, path, *, params):
            assert path == "/futures/usdt/funding_rate"
            assert params == {"contract": "BTC_USDT", "limit": 1000, "from": 1759000000, "to": 1761000000}
            return Response()

    result = asyncio.run(fetch_symbol_with_provenance(
        Client(), "BTCUSDT", from_timestamp=1759000000, to_timestamp=1761000000
    ))
    assert result["raw_response"] == raw
    assert result["provenance"]["response_sha256"] == raw_response_sha256(raw)
    assert result["provenance"]["response_byte_length"] == len(raw)
    assert result["provenance"]["data_authenticity_verified"] is False
    assert len(result["records"]) == 1


def test_fetch_symbol_with_provenance_rejects_non_integer_time_inputs():
    import pytest
    from app.market.funding_history import fetch_symbol_with_provenance

    class Client:
        async def get(self, *args, **kwargs):
            raise AssertionError("network must not be called for invalid arguments")

    with pytest.raises(ValueError):
        asyncio.run(fetch_symbol_with_provenance(Client(), "BTCUSDT", from_timestamp=1.5))



def test_collect_funding_history_provenance_mode_is_opt_in_and_memory_only(monkeypatch):
    import app.market.funding_history as module

    raw = b'[{"t":1760000000,"r":"0.0001"}]'

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

    async def fake_fetch(client, symbol, *, limit=1000, from_timestamp=None, to_timestamp=None):
        return {
            "records": [{
                "symbol": symbol,
                "timestamp": 1760000000,
                "funding_rate": 0.0001,
                "fetched_at": "2026-12-24T00:00:00+00:00",
            }],
            "provenance": {"source_id": "gateio:funding:test", "response_sha256": "a" * 64},
            "request_params": {"contract": "BTC_USDT", "limit": 1000, "to": 1760003600},
            "raw_response": raw,
        }

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kwargs: FakeClient())
    monkeypatch.setattr(module, "fetch_symbol_with_provenance", fake_fetch)
    monkeypatch.setattr(module.asyncio, "sleep", no_sleep)

    payload = asyncio.run(collect_funding_history(
        ("BTCUSDT",), to_timestamp=1760003600, include_provenance=True
    ))
    assert len(payload["records"]) == 1
    assert payload["source_batches"][0]["raw_response"] == raw
    assert payload["source_batches"][0]["provenance"]["source_id"] == "gateio:funding:test"
    assert payload["provenance_mode"] == "raw_bytes_in_memory_not_persisted"



def test_fetch_symbol_with_provenance_rejects_limit_saturated_response():
    import pytest
    from app.market.funding_history import fetch_symbol_with_provenance

    class Response:
        content = b'[{"t":1760000000,"r":"0.0001"},{"t":1760003600,"r":"0.0002"}]'
        def raise_for_status(self):
            return None

    class Client:
        async def get(self, *args, **kwargs):
            return Response()

    with pytest.raises(ValueError, match="completeness is ambiguous"):
        asyncio.run(fetch_symbol_with_provenance(
            Client(), "BTCUSDT", limit=2,
            from_timestamp=1760000000, to_timestamp=1760003600,
        ))


def test_adaptive_provenance_pagination_splits_saturated_range_and_keeps_leaf_evidence():
    from app.market.funding_history import fetch_symbol_with_provenance_adaptive

    calls = []

    class Response:
        def __init__(self, rows):
            import json
            self.content = json.dumps(rows).encode()

        def raise_for_status(self):
            return None

    class Client:
        async def get(self, path, *, params):
            start, end = params["from"], params["to"]
            calls.append((start, end))
            if (start, end) == (100, 199):
                return Response([{"t": 110, "r": "0.001"}, {"t": 160, "r": "0.002"}])
            if (start, end) == (100, 149):
                return Response([{"t": 110, "r": "0.001"}])
            if (start, end) == (150, 199):
                return Response([{"t": 160, "r": "0.002"}])
            raise AssertionError(f"unexpected range {(start, end)}")

    result = asyncio.run(fetch_symbol_with_provenance_adaptive(
        Client(), "BTCUSDT", from_timestamp=100, to_timestamp=199,
        limit=2, boundary_semantics="inclusive",
    ))
    assert calls == [(100, 199), (100, 149), (150, 199)]
    assert [row["timestamp"] for row in result["records"]] == [110, 160]
    assert len(result["source_batches"]) == 2
    assert all(batch["raw_response"] for batch in result["source_batches"])
    assert result["pagination"]["leaf_batch_count"] == 2


def test_adaptive_provenance_pagination_fails_closed_without_boundary_acknowledgement():
    import pytest
    from app.market.funding_history import fetch_symbol_with_provenance_adaptive

    class Client:
        async def get(self, *args, **kwargs):
            raise AssertionError("must not call network without boundary acknowledgement")

    with pytest.raises(ValueError, match="boundary_semantics"):
        asyncio.run(fetch_symbol_with_provenance_adaptive(
            Client(), "BTCUSDT", from_timestamp=100, to_timestamp=200,
        ))


def test_adaptive_provenance_pagination_returns_no_partial_result_if_child_fails():
    import pytest
    from app.market.funding_history import fetch_symbol_with_provenance_adaptive

    class Response:
        def __init__(self, content):
            self.content = content
        def raise_for_status(self):
            return None

    class Client:
        async def get(self, path, *, params):
            if (params["from"], params["to"]) == (100, 199):
                return Response(b'[{"t":110,"r":"0.001"},{"t":160,"r":"0.002"}]')
            if params["from"] == 100:
                return Response(b'[{"t":110,"r":"0.001"}]')
            raise RuntimeError("simulated second-child failure")

    with pytest.raises(RuntimeError, match="second-child"):
        asyncio.run(fetch_symbol_with_provenance_adaptive(
            Client(), "BTCUSDT", from_timestamp=100, to_timestamp=199,
            limit=2, boundary_semantics="inclusive",
        ))


def test_adaptive_provenance_pagination_stops_at_saturated_single_second():
    import pytest
    from app.market.funding_history import (
        FundingResponseLimitReached,
        fetch_symbol_with_provenance_adaptive,
    )

    class Response:
        content = b'[{"t":100,"r":"0.001"}]'
        def raise_for_status(self):
            return None

    class Client:
        async def get(self, *args, **kwargs):
            return Response()

    with pytest.raises(FundingResponseLimitReached, match="minimum safe range"):
        asyncio.run(fetch_symbol_with_provenance_adaptive(
            Client(), "BTCUSDT", from_timestamp=100, to_timestamp=100,
            limit=1, boundary_semantics="inclusive",
        ))
