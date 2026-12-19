from __future__ import annotations

import math
import pytest

from app.risk.sizing import calculate_position_size
from app.strategy.vol_target import VolTargetOverlay


def _series_with_daily_log_return(n: int, step_return: float, start: float = 100.0) -> list[float]:
    closes = [start]
    for i in range(1, n):
        sign = 1.0 if i % 2 == 0 else -1.0
        closes.append(closes[-1] * math.exp(sign * step_return))
    return closes


def test_vol_target_warmup_and_invalid_inputs_fail_closed() -> None:
    overlay = VolTargetOverlay(target_ann_vol=0.20, lookback_days=30, deadband=0.05)

    short_closes = [100.0] * 25
    res = overlay.compute_target_weight(closes=short_closes, signal_side="LONG", current_weight=0.0)
    assert res.target_weight == 0.0
    assert res.rebalanced is False

    bad_closes = [100.0] * 30 + [float("nan")]
    res_nan = overlay.compute_target_weight(closes=bad_closes, signal_side="LONG", current_weight=0.5)
    assert res_nan.target_weight == 0.0


def test_vol_target_never_exceeds_unlevered_long_only_cap() -> None:
    overlay = VolTargetOverlay(target_ann_vol=0.20, lookback_days=30, deadband=0.05, max_weight=1.0)
    calm_closes = _series_with_daily_log_return(35, step_return=0.001)
    res = overlay.compute_target_weight(closes=calm_closes, signal_side="LONG", current_weight=0.0)
    assert 0.0 < res.target_weight <= 1.0
    assert res.raw_weight > 1.0
    assert res.target_weight == 1.0


def test_vol_target_deadband_suppresses_small_rebalance() -> None:
    overlay = VolTargetOverlay(target_ann_vol=0.20, lookback_days=30, deadband=0.05)
    closes = _series_with_daily_log_return(35, step_return=0.02)
    first = overlay.compute_target_weight(closes=closes, signal_side="LONG", current_weight=0.0)
    assert first.rebalanced is True

    near_current = min(1.0, first.target_weight + 0.02)
    second = overlay.compute_target_weight(closes=closes, signal_side="LONG", current_weight=near_current)
    assert second.rebalanced is False
    assert second.target_weight == pytest.approx(near_current)


def test_vol_target_close_and_short_are_safe() -> None:
    overlay = VolTargetOverlay()
    closes = _series_with_daily_log_return(35, step_return=0.015)

    close_res = overlay.compute_target_weight(closes=closes, signal_side="CLOSE", current_weight=0.7)
    assert close_res.target_weight == 0.0
    assert close_res.rebalanced is True

    short_res = overlay.compute_target_weight(closes=closes, signal_side="SHORT", current_weight=0.5)
    assert short_res.target_weight == 0.0


def test_p1_fee_aware_buy_sizing_respects_cash_and_zero_fee_parity() -> None:
    cash = 1000.0
    entry = 100.0
    stop = 95.0

    q_zero, _, _ = calculate_position_size(
        equity=cash,
        entry_price=entry,
        stop_price=stop,
        risk_per_trade=0.02,
        maximum_position_pct=1.0,
        minimum_position_size=0.0,
        fee_rate=0.0,
        cash_available=cash,
        side="LONG",
    )
    assert q_zero == pytest.approx(4.0)

    fee_rate = 0.001
    q_fee, _, notional_fee = calculate_position_size(
        equity=cash,
        entry_price=entry,
        stop_price=stop,
        risk_per_trade=0.50,
        maximum_position_pct=1.0,
        minimum_position_size=0.0,
        fee_rate=fee_rate,
        cash_available=cash,
        side="LONG",
    )
    total_cost = notional_fee * (1.0 + fee_rate)
    assert q_fee > 0.0
    assert total_cost <= cash + 1e-9

def test_main_vol_target_enabled_default_off_and_opt_in(monkeypatch) -> None:
    import asyncio
    import types
    import app.main as main_mod

    created_overlays: list[dict[str, object]] = []

    class _FakeOverlay:
        def __init__(self, **kwargs) -> None:
            created_overlays.append(kwargs)

    class _FakeWarmup:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def warmup(self) -> dict[str, object]:
            return {}

        def run(self, *args, **kwargs) -> None:
            return None

    class _FakeOrchestrator:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def run(self) -> None:
            return None

    fake_engine = types.SimpleNamespace(
        broker=types.SimpleNamespace(positions={}),
        position_manager=types.SimpleNamespace(positions={}),
    )

    monkeypatch.setattr(main_mod, "VolTargetOverlay", _FakeOverlay)
    monkeypatch.setattr(main_mod, "MarketWarmup", _FakeWarmup)
    monkeypatch.setattr(main_mod, "TradingOrchestrator", _FakeOrchestrator)
    monkeypatch.setattr(
        main_mod,
        "reconcile_trading_state",
        lambda *a, **kw: types.SimpleNamespace(actions=()),
    )
    monkeypatch.setattr(main_mod, "create_paper_trading_engine", lambda *a, **kw: fake_engine)
    monkeypatch.setattr(main_mod, "PaperTradingRunner", lambda *a, **kw: object())
    monkeypatch.setattr(main_mod, "TradingCoordinator", lambda *a, **kw: object())
    monkeypatch.setattr(main_mod, "MarketTradingService", lambda *a, **kw: object())
    monkeypatch.setattr(main_mod, "BinanceProvider", lambda *a, **kw: object(), raising=False)
    monkeypatch.setattr(main_mod, "GateIoProvider", lambda *a, **kw: object(), raising=False)

    for fn_name in (
        "initialize_database",
        "initialize_candle_database",
        "initialize_position_database",
        "initialize_pending_intents_database",
    ):
        monkeypatch.setattr(main_mod, fn_name, lambda *a, **kw: None, raising=False)

    for attr in dir(main_mod):
        if "collector" in attr.lower() and callable(getattr(main_mod, attr)):
            monkeypatch.setattr(main_mod, attr, lambda *a, **kw: object())

    monkeypatch.delenv("VOL_TARGET_ENABLED", raising=False)
    asyncio.run(main_mod.main())
    assert created_overlays == []

    monkeypatch.setenv("VOL_TARGET_ENABLED", "true")
    monkeypatch.setenv("VOL_TARGET_ANN_VOL", "0.20")
    monkeypatch.setenv("VOL_TARGET_LOOKBACK_DAYS", "30")
    monkeypatch.setenv("VOL_TARGET_DEADBAND", "0.05")
    asyncio.run(main_mod.main())
    assert len(created_overlays) == 1
    assert created_overlays[0]["target_ann_vol"] == 0.20
    assert created_overlays[0]["lookback_days"] == 30
    assert created_overlays[0]["deadband"] == 0.05
    assert created_overlays[0]["max_weight"] == 1.0

