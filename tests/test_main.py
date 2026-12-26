import pytest

import app.main as main_module


@pytest.mark.anyio
async def test_main_wires_paper_trading_pipeline(monkeypatch):
    created = {}
    events = []

    class FakeEngine:
        pass

    class FakeProvider:
        pass

    class FakeWarmup:
        def __init__(
            self,
            *,
            provider,
            symbols,
            limit,
            timeframe="1m",
        ):
            created["warmup_provider"] = provider
            created["warmup_symbols"] = symbols
            created["warmup_limit"] = limit
            created["warmup_timeframe"] = timeframe
            events.append("warmup_created")

        async def warmup(self):
            events.append("warmup_run")
            return {
                symbol: 100
                for symbol in main_module.settings.symbols
            }

    class FakeCollector:
        def __init__(
            self,
            *,
            provider,
            symbols,
            interval_seconds,
            timeframe="1m",
        ):
            created["provider"] = provider
            created["symbols"] = symbols
            created["collector_interval"] = interval_seconds
            created["collector_timeframe"] = timeframe
            events.append("collector_created")

        async def collect_once(self):
            pass

    class FakeRunner:
        def __init__(
            self,
            *,
            execution_engine,
            stop_policy,
            defer_execution,
            reversal_cooldown_seconds=0.0,
            reversal_min_move_bps=0.0,
            breakeven_trigger_r=0.0,
            breakeven_buffer_bps=0.0,
        ):
            created["runner_engine"] = execution_engine
            created["runner_stop_policy"] = stop_policy
            created["runner_defer_execution"] = defer_execution
            events.append("runner_created")

    class FakeCoordinator:
        def __init__(self, *, runner):
            created["coordinator_runner"] = runner
            events.append("coordinator_created")

    class FakeTradingService:
        def __init__(self, *, coordinator, timeframe="1m", max_candle_age=None):
            created["service_coordinator"] = coordinator
            created["service_timeframe"] = timeframe
            created["service_max_candle_age"] = max_candle_age
            events.append("service_created")

    class FakeStrategy:
        def __init__(
            self,
            *,
            fast_period,
            slow_period,
            atr_period,
            minimum_atr,
        ):
            created.setdefault("strategies", []).append(
                {
                    "fast_period": fast_period,
                    "slow_period": slow_period,
                    "atr_period": atr_period,
                    "minimum_atr": minimum_atr,
                }
            )
            events.append("strategy_created")

    class FakeOrchestrator:
        def __init__(
            self,
            *,
            collector,
            trading_service,
            strategies,
            interval_seconds,
        ):
            created["orchestrator_collector"] = collector
            created["orchestrator_service"] = trading_service
            created["orchestrator_strategies"] = strategies
            created["orchestrator_interval"] = interval_seconds
            events.append("orchestrator_created")

        async def run(self):
            events.append("orchestrator_run")
            created["orchestrator_run"] = True

    def fake_create_engine(
        *,
        initial_cash,
        fee_rate=0.001,
        slippage_bps=0.0,
        risk_config=None,
        max_mark_age=None,
        timeframe="1m",
    ):
        created["initial_cash"] = initial_cash
        created["fee_rate"] = fee_rate
        created["risk_config"] = risk_config
        created["engine_timeframe"] = timeframe
        created["engine_max_mark_age"] = max_mark_age
        engine = FakeEngine()
        created["engine"] = engine
        events.append("engine_created")
        return engine

    monkeypatch.setattr(
        main_module.settings,
        "defer_execution",
        False,
    )
    monkeypatch.setattr(
        main_module.settings,
        "market_data_provider",
        "binance",
    )
    monkeypatch.setattr(
        main_module,
        "create_paper_trading_engine",
        fake_create_engine,
    )
    monkeypatch.setattr(
        main_module,
        "BinanceProvider",
        FakeProvider,
    )
    monkeypatch.setattr(
        main_module,
        "MarketWarmup",
        FakeWarmup,
    )
    monkeypatch.setattr(
        main_module,
        "MarketCollector",
        FakeCollector,
    )
    monkeypatch.setattr(
        main_module,
        "PaperTradingRunner",
        FakeRunner,
    )
    monkeypatch.setattr(
        main_module,
        "TradingCoordinator",
        FakeCoordinator,
    )
    monkeypatch.setattr(
        main_module,
        "MarketTradingService",
        FakeTradingService,
    )
    monkeypatch.setattr(
        main_module,
        "StrategyEngine",
        FakeStrategy,
    )
    monkeypatch.setattr(
        main_module,
        "TradingOrchestrator",
        FakeOrchestrator,
    )

    await main_module.main()

    assert created["initial_cash"] == 10_000.0

    assert isinstance(
        created["provider"],
        FakeProvider,
    )

    assert created["warmup_provider"] is created["provider"]
    assert created["warmup_symbols"] == main_module.settings.symbols
    assert created["warmup_limit"] == 100

    assert created["symbols"] == main_module.settings.symbols
    assert (
        created["collector_interval"]
        == main_module.settings.market_poll_interval_seconds
    )

    assert created["runner_engine"] is created["engine"]

    # Deferred execution is wired from settings and is OFF by default.
    assert (
        created["runner_defer_execution"]
        is main_module.settings.defer_execution
    )
    assert created["runner_defer_execution"] is False

    assert created["coordinator_runner"] is not None
    assert created["service_coordinator"] is not None
    assert created["service_max_candle_age"] == created["engine_max_mark_age"]

    assert (
        created["orchestrator_collector"] is not None
    )
    assert (
        created["orchestrator_service"] is not None
    )

    assert set(
        created["orchestrator_strategies"].keys()
    ) == set(main_module.settings.symbols)

    assert len(created["strategies"]) == len(
        main_module.settings.symbols
    )

    for strategy_config in created["strategies"]:
        assert strategy_config == {
            "fast_period": main_module.settings.strategy_fast_period,
            "slow_period": main_module.settings.strategy_slow_period,
            "atr_period": main_module.settings.strategy_atr_period,
            "minimum_atr": main_module.settings.strategy_minimum_atr,
        }

    assert (
        created["orchestrator_interval"]
        == main_module.settings.market_poll_interval_seconds
    )

    assert created["orchestrator_run"] is True

    assert events.index("warmup_run") < events.index(
        "orchestrator_created"
    )
    assert events.index("warmup_run") < events.index(
        "orchestrator_run"
    )


@pytest.mark.anyio
async def test_main_initializes_all_databases(monkeypatch):
    initialized = {}

    def fake_initialize_database():
        initialized["database"] = True

    def fake_initialize_candle_database():
        initialized["candles"] = True

    def fake_initialize_position_database():
        initialized["positions"] = True

    class FakeProvider:
        pass

    class FakeWarmup:
        def __init__(
            self,
            *,
            provider,
            symbols,
            limit,
            timeframe="1m",
        ):
            pass

        async def warmup(self):
            return {}

    class FakeCollector:
        def __init__(
            self,
            *,
            provider,
            symbols,
            interval_seconds,
            timeframe="1m",
        ):
            pass

    class FakeRunner:
        def __init__(
            self,
            *,
            execution_engine,
            stop_policy,
            defer_execution,
            reversal_cooldown_seconds=0.0,
            reversal_min_move_bps=0.0,
            breakeven_trigger_r=0.0,
            breakeven_buffer_bps=0.0,
        ):
            pass

    class FakeCoordinator:
        def __init__(self, *, runner):
            pass

    class FakeTradingService:
        def __init__(self, *, coordinator, timeframe="1m", max_candle_age=None):
            pass

    class FakeStrategy:
        def __init__(
            self,
            *,
            fast_period,
            slow_period,
            atr_period,
            minimum_atr,
        ):
            pass

    class FakeOrchestrator:
        def __init__(
            self,
            *,
            collector,
            trading_service,
            strategies,
            interval_seconds,
        ):
            pass

        async def run(self):
            pass

    def fake_initialize_pending_intents_database():
        initialized["intents"] = True

    def fake_create_engine(
        *,
        initial_cash,
        fee_rate=0.001,
        slippage_bps=0.0,
        risk_config=None,
        max_mark_age=None,
        timeframe="1m",
    ):
        return object()

    monkeypatch.setattr(
        main_module,
        "initialize_database",
        fake_initialize_database,
    )
    monkeypatch.setattr(
        main_module,
        "initialize_candle_database",
        fake_initialize_candle_database,
    )
    monkeypatch.setattr(
        main_module,
        "initialize_position_database",
        fake_initialize_position_database,
    )
    monkeypatch.setattr(
        main_module,
        "initialize_pending_intents_database",
        fake_initialize_pending_intents_database,
    )
    monkeypatch.setattr(
        main_module.settings,
        "defer_execution",
        False,
    )
    monkeypatch.setattr(
        main_module.settings,
        "market_data_provider",
        "binance",
    )
    monkeypatch.setattr(
        main_module,
        "create_paper_trading_engine",
        fake_create_engine,
    )
    monkeypatch.setattr(
        main_module,
        "BinanceProvider",
        FakeProvider,
    )
    monkeypatch.setattr(
        main_module,
        "MarketWarmup",
        FakeWarmup,
    )
    monkeypatch.setattr(
        main_module,
        "MarketCollector",
        FakeCollector,
    )
    monkeypatch.setattr(
        main_module,
        "PaperTradingRunner",
        FakeRunner,
    )
    monkeypatch.setattr(
        main_module,
        "TradingCoordinator",
        FakeCoordinator,
    )
    monkeypatch.setattr(
        main_module,
        "MarketTradingService",
        FakeTradingService,
    )
    monkeypatch.setattr(
        main_module,
        "StrategyEngine",
        FakeStrategy,
    )
    monkeypatch.setattr(
        main_module,
        "TradingOrchestrator",
        FakeOrchestrator,
    )

    await main_module.main()

    assert initialized == {
        "database": True,
        "candles": True,
        "positions": True,
        "intents": True,
    }
