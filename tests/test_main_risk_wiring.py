from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

from app import main as app_main


def _patch_runtime_entrypoints(monkeypatch, captured: dict) -> None:
    monkeypatch.setattr(app_main, "initialize_database", lambda: None)
    monkeypatch.setattr(app_main, "initialize_candle_database", lambda: None)
    monkeypatch.setattr(app_main, "initialize_position_database", lambda: None)
    monkeypatch.setattr(app_main, "initialize_pending_intents_database", lambda: None)

    def fake_create_engine(**kwargs):
        captured["engine"] = kwargs
        return SimpleNamespace(
            broker=SimpleNamespace(),
            position_manager=SimpleNamespace(),
        )

    class DummyWarmup:
        def __init__(self, **kwargs):
            captured["warmup"] = kwargs

        async def warmup(self):
            return {}

    class DummyOrchestrator:
        def __init__(self, **kwargs):
            captured["orchestrator"] = kwargs

        async def run(self):
            return None

    monkeypatch.setattr(app_main, "create_paper_trading_engine", fake_create_engine)
    monkeypatch.setattr(app_main, "MarketWarmup", DummyWarmup)
    monkeypatch.setattr(app_main, "TradingOrchestrator", DummyOrchestrator)


def test_main_passes_configured_risk_fee_and_strategy_settings(monkeypatch):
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
            timeframe="5m",
            risk_per_trade=0.015,
            maximum_position_pct=0.20,
            daily_loss_limit_pct=0.04,
            max_drawdown_pct=0.12,
            max_concurrent_positions=2,
            minimum_position_size=0.005,
            paper_fee_rate=0.0005,
            strategy_fast_period=9,
            strategy_slow_period=21,
            strategy_atr_period=14,
            strategy_minimum_atr=0.25,
            stop_atr_multiplier=2.5,
        ),
    )

    asyncio.run(app_main.main())

    engine_kwargs = captured["engine"]
    assert engine_kwargs["initial_cash"] == 10_000.0
    assert engine_kwargs["fee_rate"] == 0.0005
    assert engine_kwargs["timeframe"] == "5m"
    # max(20*2, 300*2, 120) == 600 for a 5m timeframe.
    assert engine_kwargs["max_mark_age"] == timedelta(seconds=600)
    assert captured["warmup"]["timeframe"] == "5m"
    rc = engine_kwargs["risk_config"]
    assert rc.risk_per_trade == 0.015
    assert rc.maximum_position_pct == 0.20
    assert rc.daily_loss_limit_pct == 0.04
    assert rc.max_drawdown_pct == 0.12
    assert rc.max_concurrent_positions == 2
    assert rc.minimum_position_size == 0.005

    orch_kwargs = captured["orchestrator"]
    assert orch_kwargs["collector"].timeframe == "5m"
    assert orch_kwargs["trading_service"].timeframe == "5m"
    assert (
        orch_kwargs["trading_service"].max_candle_age
        == timedelta(seconds=600)
    )
    runner = orch_kwargs["trading_service"].coordinator.runner
    assert runner.stop_policy.atr_multiplier == 2.5

    strategies = orch_kwargs["strategies"]
    assert set(strategies.keys()) == {"BTCUSDT", "PAXGUSDT"}
    btc_strategy = strategies["BTCUSDT"]
    assert btc_strategy.fast_period == 9
    assert btc_strategy.slow_period == 21
    assert btc_strategy.atr_period == 14
    assert btc_strategy.minimum_atr == 0.25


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

    engine_kwargs = captured["engine"]
    assert engine_kwargs["initial_cash"] == 10_000.0
    assert engine_kwargs["fee_rate"] == 0.001
    # Minimal stub has no timeframe: defaults to "1m" and the legacy
    # max(15*2, 60*2, 120) == 120s staleness bound.
    assert engine_kwargs["timeframe"] == "1m"
    assert engine_kwargs["max_mark_age"] == timedelta(seconds=120)
    assert captured["warmup"]["timeframe"] == "1m"
    assert (
        captured["orchestrator"]["trading_service"].max_candle_age
        == timedelta(seconds=120)
    )
    rc = engine_kwargs["risk_config"]
    assert rc.risk_per_trade == 0.01
    assert rc.maximum_position_pct == 1.0
    assert rc.daily_loss_limit_pct == 0.03
    assert rc.max_drawdown_pct == 0.10
    assert rc.max_concurrent_positions == 1
    assert rc.minimum_position_size == 0.0

    orch_kwargs = captured["orchestrator"]
    assert orch_kwargs["collector"].timeframe == "1m"
    assert orch_kwargs["trading_service"].timeframe == "1m"
    runner = orch_kwargs["trading_service"].coordinator.runner
    assert runner.stop_policy.atr_multiplier == 1.5

    btc_strategy = orch_kwargs["strategies"]["BTCUSDT"]
    assert btc_strategy.fast_period == 3
    assert btc_strategy.slow_period == 5
    assert btc_strategy.atr_period == 3
    assert btc_strategy.minimum_atr == 0.0
