from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app import main as app_main


def _patch_runtime_entrypoints(monkeypatch, captured: dict) -> None:
    monkeypatch.setattr(app_main, "initialize_database", lambda: None)
    monkeypatch.setattr(app_main, "initialize_candle_database", lambda: None)
    monkeypatch.setattr(app_main, "initialize_position_database", lambda: None)
    monkeypatch.setattr(app_main, "initialize_pending_intents_database", lambda: None)

    def fake_create_engine(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            broker=SimpleNamespace(),
            position_manager=SimpleNamespace(),
        )

    class DummyWarmup:
        def __init__(self, **kwargs):
            pass

        async def warmup(self):
            return {}

    class DummyOrchestrator:
        def __init__(self, **kwargs):
            pass

        async def run(self):
            return None

    monkeypatch.setattr(app_main, "create_paper_trading_engine", fake_create_engine)
    monkeypatch.setattr(app_main, "MarketWarmup", DummyWarmup)
    monkeypatch.setattr(app_main, "TradingOrchestrator", DummyOrchestrator)


def test_main_passes_configured_risk_and_fee_settings_to_engine(monkeypatch):
    captured: dict = {}
    _patch_runtime_entrypoints(monkeypatch, captured)
    monkeypatch.setattr(
        app_main,
        "settings",
        SimpleNamespace(
            environment="test",
            defer_execution=False,
            market_data_provider="gateio",
            symbols=["BTCUSDT", "PAXGUSDT"],
            market_poll_interval_seconds=20,
            risk_per_trade=0.015,
            maximum_position_pct=0.20,
            daily_loss_limit_pct=0.04,
            max_drawdown_pct=0.12,
            max_concurrent_positions=2,
            minimum_position_size=0.005,
            paper_fee_rate=0.0005,
        ),
    )

    asyncio.run(app_main.main())

    assert captured["initial_cash"] == 10_000.0
    assert captured["fee_rate"] == 0.0005
    rc = captured["risk_config"]
    assert rc.risk_per_trade == 0.015
    assert rc.maximum_position_pct == 0.20
    assert rc.daily_loss_limit_pct == 0.04
    assert rc.max_drawdown_pct == 0.12
    assert rc.max_concurrent_positions == 2
    assert rc.minimum_position_size == 0.005


def test_main_falls_back_to_defaults_on_minimal_settings_stub(monkeypatch):
    captured: dict = {}
    _patch_runtime_entrypoints(monkeypatch, captured)
    monkeypatch.setattr(
        app_main,
        "settings",
        SimpleNamespace(
            environment="test",
            defer_execution=False,
            symbols=["BTCUSDT"],
            market_poll_interval_seconds=15,
        ),
    )

    asyncio.run(app_main.main())

    assert captured["initial_cash"] == 10_000.0
    assert captured["fee_rate"] == 0.001
    rc = captured["risk_config"]
    assert rc.risk_per_trade == 0.01
    assert rc.maximum_position_pct == 1.0
    assert rc.daily_loss_limit_pct == 0.03
    assert rc.max_drawdown_pct == 0.10
    assert rc.max_concurrent_positions == 1
    assert rc.minimum_position_size == 0.0
