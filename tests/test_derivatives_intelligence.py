from datetime import datetime, timezone, timedelta
import json

from app.market.derivatives import build_snapshot, analyze_snapshot, write_snapshot, _contract
from app.dashboard_derivatives import read_derivatives_intelligence


def sample(symbol="BTCUSDT", oi=1000, funding=0.0001, mark=50000):
    return build_snapshot(
        symbol,
        {"mark_price": str(mark), "index_price": str(mark - 10), "funding_rate": str(funding),
         "volume_24h": "250000000", "funding_next_apply": 1760000000},
        {"time": str(int(datetime.now(timezone.utc).timestamp())), "open_interest": str(oi), "long_liq_usd": "1000000", "short_liq_usd": "200000", "lsr_taker": "1.1", "lsr_account": "0.95", "top_lsr_size": "1.2", "top_lsr_account": "1.05"},
        {"bids": [{"p": "49999", "s": "2"}, {"p": "49995", "s": "3"}],
         "asks": [{"p": "50001", "s": "1"}, {"p": "50005", "s": "2"}]},
        contract_info={"quanto_multiplier": "0.0001", "funding_interval": 28800,
                       "funding_next_apply": 1760000000},
        observed_at=datetime.now(timezone.utc),
    )


def test_contract_normalization_and_rejection():
    assert _contract("BTCUSDT") == "BTC_USDT"
    assert _contract("eth_usdt") == "ETH_USDT"
    try:
        _contract("BTCUSD")
    except ValueError:
        pass
    else:
        raise AssertionError("non-USDT symbol should be rejected")


def test_snapshot_computes_spread_depth_and_oi_value():
    snap = sample()
    assert snap.contract_multiplier == 0.0001
    assert snap.funding_interval_seconds == 28800
    assert snap.next_funding_time == datetime.fromtimestamp(1760000000, tz=timezone.utc).isoformat()
    assert snap.open_interest_usd == 5_000
    assert abs(snap.bid_depth_usd_10bps - 24.9983) < 1e-6
    assert abs(snap.ask_depth_usd_10bps - 15.0011) < 1e-6
    assert abs(snap.mark_index_basis_bps - ((50000 / 49990 - 1) * 10000)) < 1e-9
    assert snap.spread_bps > 0
    assert snap.bid_depth_usd_10bps is not None
    assert snap.ask_depth_usd_10bps is not None
    assert snap.book_imbalance is not None
    assert snap.data_quality == "COMPLETE"
    assert snap.stats_timestamp is not None
    assert snap.long_liquidations_usd == 1_000_000
    assert snap.short_liquidations_usd == 200_000
    assert snap.liquidation_imbalance > 0.6
    assert snap.taker_long_short_ratio == 1.1


def test_analysis_flags_extreme_funding_and_does_not_issue_trade():
    previous = sample(oi=1000)
    current = sample(oi=1050, funding=0.002)
    result = analyze_snapshot(current, previous=previous, mark_price_change_pct=1.2)
    assert "EXTREME_POSITIVE_FUNDING" in result["flags"]
    assert abs(result["open_interest_change_pct"] - 5) < 1e-9
    assert result["trade_instruction"] is None
    assert any("leveraged exposure" in item for item in result["interpretations"])
    assert any("long liquidations" in item for item in result["interpretations"])


def test_analysis_marks_incomplete_data():
    snap = build_snapshot("ETHUSDT", {}, {}, {}, observed_at=datetime.now(timezone.utc))
    result = analyze_snapshot(snap)
    assert snap.data_quality == "PARTIAL"
    assert "INCOMPLETE_DATA" in result["flags"]


def test_dashboard_derivatives_waiting_and_stale_states(tmp_path):
    missing = read_derivatives_intelligence(tmp_path / "missing.json")
    assert missing["status"] == "WAITING"
    assert missing["available"] is False

    path = tmp_path / "latest.json"
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    snap = build_snapshot(
        "BTCUSDT", {"mark_price": "10", "funding_rate": "0"},
        {"open_interest": "5"}, {"bids": [], "asks": []}, observed_at=old,
    )
    path.write_text(json.dumps({
        "schema_version": 1, "generated_at": old.isoformat(),
        "provider": "test", "mode": "read_only",
        "records": [snap.__dict__ if hasattr(snap, "__dict__") else {
            field: getattr(snap, field) for field in snap.__dataclass_fields__
        }], "errors": {},
    }), encoding="utf-8")
    stale = read_derivatives_intelligence(path)
    assert stale["status"] == "STALE"
    assert stale["available"] is True


def test_snapshot_writer_preserves_previous_observation_for_deltas(tmp_path):
    path = tmp_path / "latest.json"
    old = sample(oi=1000, mark=50000)
    new = sample(oi=1050, mark=51000)
    write_snapshot({
        "schema_version": 1, "generated_at": old.observed_at,
        "provider": "test", "mode": "read_only",
        "records": [{field: getattr(old, field) for field in old.__dataclass_fields__}],
        "errors": {},
    }, path)
    write_snapshot({
        "schema_version": 1, "generated_at": new.observed_at,
        "provider": "test", "mode": "read_only",
        "records": [{field: getattr(new, field) for field in new.__dataclass_fields__}],
        "errors": {},
    }, path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert len(payload["previous_records"]) == 1
    assert payload["previous_records"][0]["open_interest_usd"] == old.open_interest_usd

    dashboard = read_derivatives_intelligence(path)
    analysis = dashboard["records"][0]["analysis"]
    assert abs(analysis["open_interest_change_pct"] - 5) < 1e-9
    assert abs(analysis["open_interest_contracts_change_pct"] - 5) < 1e-9
    assert abs(analysis["open_interest_usd_change_pct"] - 7.1) < 1e-9
    assert abs(analysis["mark_price_change_pct"] - 2) < 1e-9


def test_dashboard_derivatives_marks_incomplete_data_partial_and_future_clock_stale(tmp_path):
    path = tmp_path / "latest.json"
    now = datetime.now(timezone.utc)
    partial = build_snapshot(
        "BTCUSDT",
        {"mark_price": "50000", "index_price": "49990", "funding_rate": "0.0001", "volume_24h": "1000"},
        {"time": str(int(now.timestamp()))},
        {"bids": [{"p": "49999", "s": 2}], "asks": [{"p": "50001", "s": 2}]},
        contract_info={"quanto_multiplier": "0.0001"},
        observed_at=now,
    )
    path.write_text(json.dumps({
        "schema_version": 1, "generated_at": now.isoformat(),
        "provider": "test", "mode": "read_only",
        "records": [{field: getattr(partial, field) for field in partial.__dataclass_fields__}],
        "errors": {},
    }), encoding="utf-8")
    result = read_derivatives_intelligence(path)
    assert result["status"] == "PARTIAL"
    assert any("incomplete derivatives fields" in warning for warning in result["warnings"])

    future = now + timedelta(minutes=10)
    future_snapshot = sample()
    raw = {field: getattr(future_snapshot, field) for field in future_snapshot.__dataclass_fields__}
    raw["observed_at"] = future.isoformat()
    raw["stats_timestamp"] = future.isoformat()
    path.write_text(json.dumps({
        "schema_version": 1, "generated_at": future.isoformat(),
        "provider": "test", "mode": "read_only",
        "records": [raw], "errors": {},
    }), encoding="utf-8")
    future_result = read_derivatives_intelligence(path)
    assert future_result["status"] == "STALE"
    assert any("future-dated" in warning for warning in future_result["warnings"])
