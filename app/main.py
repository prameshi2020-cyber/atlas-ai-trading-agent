import asyncio
from datetime import timedelta
import logging

from app.config.settings import (
    DEFAULT_DAILY_LOSS_LIMIT_PCT,
    DEFAULT_MARKET_DATA_PROVIDER,
    DEFAULT_MAX_CONCURRENT_POSITIONS,
    DEFAULT_MAX_DRAWDOWN_PCT,
    DEFAULT_MAXIMUM_POSITION_PCT,
    DEFAULT_MINIMUM_POSITION_SIZE,
    DEFAULT_PAPER_FEE_RATE,
    DEFAULT_PAPER_SLIPPAGE_BPS,
    DEFAULT_RISK_PER_TRADE,
    DEFAULT_STOP_ATR_MULTIPLIER,
    DEFAULT_STRATEGY_ATR_PERIOD,
    DEFAULT_STRATEGY_FAST_PERIOD,
    DEFAULT_STRATEGY_MINIMUM_ATR,
    DEFAULT_STRATEGY_SLOW_PERIOD,
    DEFAULT_TIMEFRAME,
    parse_timeframe,
    settings,
)
from app.database.models import (
    initialize_database,
    initialize_candle_database,
    initialize_pending_intents_database,
    initialize_position_database,
)
from app.market.binance import BinanceProvider
from app.market.gateio import GateIoProvider
from app.market.collector import MarketCollector
from app.market.status_store import write_market_status
from app.market.warmup import MarketWarmup
from app.risk.models import RiskConfig
import os
from app.strategy.daily_trend_atr import DailyTrendAtrStrategy
from app.strategy.vol_target import VolTargetOverlay
from app.strategy.engine import StrategyEngine
from app.strategy.stop_policy import StopPolicy
from app.trading.bootstrap import create_paper_trading_engine
from app.trading.coordinator import TradingCoordinator
from app.trading.market_service import MarketTradingService
from app.trading.orchestrator import TradingOrchestrator
from app.trading.price_provider import timeframe_delta
from app.trading.reconciliation import (
    ReconciliationError,
    reconcile_trading_state,
)
from app.trading.runner import PaperTradingRunner


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)


async def main() -> None:
    timeframe = parse_timeframe(getattr(settings, "timeframe", DEFAULT_TIMEFRAME))
    timeframe_seconds = int(timeframe_delta(timeframe).total_seconds())

    print("=" * 60)
    print("ATLAS AI Trading Agent")
    print(f"Environment: {settings.environment}")
    print(f"Timeframe: {timeframe}")
    print("=" * 60)

    initialize_database()
    initialize_candle_database()
    initialize_position_database()
    initialize_pending_intents_database()

    # Paper trading engine only.
    risk_config = RiskConfig(
        risk_per_trade=getattr(settings, "risk_per_trade", DEFAULT_RISK_PER_TRADE),
        maximum_position_pct=getattr(
            settings, "maximum_position_pct", DEFAULT_MAXIMUM_POSITION_PCT
        ),
        daily_loss_limit_pct=getattr(
            settings, "daily_loss_limit_pct", DEFAULT_DAILY_LOSS_LIMIT_PCT
        ),
        max_drawdown_pct=getattr(
            settings, "max_drawdown_pct", DEFAULT_MAX_DRAWDOWN_PCT
        ),
        max_concurrent_positions=getattr(
            settings,
            "max_concurrent_positions",
            DEFAULT_MAX_CONCURRENT_POSITIONS,
        ),
        minimum_position_size=getattr(
            settings, "minimum_position_size", DEFAULT_MINIMUM_POSITION_SIZE
        ),
    )
    max_mark_age = timedelta(
        seconds=max(
            settings.market_poll_interval_seconds * 2,
            timeframe_seconds * 2,
            120,
        )
    )
    engine = create_paper_trading_engine(
        initial_cash=10_000.0,
        fee_rate=getattr(settings, "paper_fee_rate", DEFAULT_PAPER_FEE_RATE),
        slippage_bps=getattr(
            settings, "paper_slippage_bps", DEFAULT_PAPER_SLIPPAGE_BPS
        ),
        risk_config=risk_config,
        timeframe=timeframe,
        max_mark_age=max_mark_age,
    )

    if settings.defer_execution:
        # Resolve any intent left EXECUTING by a crash, and verify that the
        # broker, position records and journal agree, BEFORE trading starts.
        # If they cannot be reconciled safely, abort instead of guessing.
        try:
            report = reconcile_trading_state(
                broker=engine.broker,
                position_manager=engine.position_manager,
            )
        except ReconciliationError as exc:
            logging.error("Startup reconciliation failed: %s", exc)
            raise SystemExit(
                f"Startup aborted: trading state cannot be reconciled safely. {exc}"
            ) from exc

        for action in report.actions:
            logging.warning(
                "Reconciled intent %s: %s (%s)",
                action.intent_id,
                action.outcome,
                action.detail,
            )

        logging.info("Deferred execution is ENABLED (defer_execution=True)")

    provider_name = getattr(
        settings,
        "market_data_provider",
        DEFAULT_MARKET_DATA_PROVIDER,
    )
    if isinstance(provider_name, str) and provider_name.strip().lower() == "gateio":
        provider = GateIoProvider()
    else:
        provider = BinanceProvider()

    warmup = MarketWarmup(
        provider=provider,
        symbols=settings.symbols,
        limit=100,
        timeframe=timeframe,
    )

    warmup_results = await warmup.warmup()

    for symbol, inserted in warmup_results.items():
        logging.info(
            "Historical warmup %s: inserted=%d candles",
            symbol,
            inserted,
        )

    collector = MarketCollector(
        provider=provider,
        symbols=settings.symbols,
        interval_seconds=settings.market_poll_interval_seconds,
        timeframe=timeframe,
    )

    runner = PaperTradingRunner(
        execution_engine=engine,
        stop_policy=StopPolicy(
            atr_multiplier=getattr(
                settings, "stop_atr_multiplier", DEFAULT_STOP_ATR_MULTIPLIER
            ),
        ),
        defer_execution=settings.defer_execution,
        reversal_cooldown_seconds=getattr(settings, "reversal_cooldown_seconds", 0.0),
        reversal_min_move_bps=getattr(settings, "reversal_min_move_bps", 0.0),
        breakeven_trigger_r=getattr(settings, "breakeven_trigger_r", 0.0),
        breakeven_buffer_bps=getattr(settings, "breakeven_buffer_bps", 0.0),
    )

    coordinator = TradingCoordinator(
        runner=runner,
    )

    trading_service = MarketTradingService(
        coordinator=coordinator,
        timeframe=timeframe,
        max_candle_age=max_mark_age,
    )

    fast_period = getattr(
        settings, "strategy_fast_period", DEFAULT_STRATEGY_FAST_PERIOD
    )
    slow_period = getattr(
        settings, "strategy_slow_period", DEFAULT_STRATEGY_SLOW_PERIOD
    )
    atr_period = getattr(
        settings, "strategy_atr_period", DEFAULT_STRATEGY_ATR_PERIOD
    )
    minimum_atr = getattr(
        settings, "strategy_minimum_atr", DEFAULT_STRATEGY_MINIMUM_ATR
    )

    strategy_name = str(
        getattr(settings, "strategy_name", os.getenv("STRATEGY_NAME", "sma_crossover"))
    ).strip().lower()

    if strategy_name == "daily_trend_atr":
        sma_window = int(os.getenv("DAILY_TREND_SMA_WINDOW", "50"))
        daily_atr_period = int(os.getenv("DAILY_TREND_ATR_PERIOD", "14"))
        hysteresis_k = float(os.getenv("DAILY_TREND_HYSTERESIS_K", "0.5"))
        strategies = {
            symbol: DailyTrendAtrStrategy(
                sma_window=sma_window,
                atr_period=daily_atr_period,
                hysteresis_atr_k=hysteresis_k,
            )
            for symbol in settings.symbols
        }
    else:
        strategies = {
            symbol: StrategyEngine(
                fast_period=fast_period,
                slow_period=slow_period,
                atr_period=atr_period,
                minimum_atr=minimum_atr,
            )
            for symbol in settings.symbols
        }

    vol_target_enabled = str(
        getattr(settings, "vol_target_enabled", os.getenv("VOL_TARGET_ENABLED", "false"))
    ).strip().lower() in {"1", "true", "yes", "on"}
    vol_target_overlay = (
        VolTargetOverlay(
            target_ann_vol=float(os.getenv("VOL_TARGET_ANN_VOL", "0.20")),
            lookback_days=int(os.getenv("VOL_TARGET_LOOKBACK_DAYS", "30")),
            deadband=float(os.getenv("VOL_TARGET_DEADBAND", "0.05")),
            max_weight=1.0,
        )
        if vol_target_enabled
        else None
    )
    _ = vol_target_overlay

    orchestrator = TradingOrchestrator(
        collector=collector,
        trading_service=trading_service,
        strategies=strategies,
        interval_seconds=settings.market_poll_interval_seconds,
    )
    # Keep the optional diagnostics sink outside the constructor contract so
    # existing orchestrator factories and test doubles remain compatible.
    orchestrator.market_status_writer = write_market_status

    await orchestrator.run()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nATLAS stopped.")
