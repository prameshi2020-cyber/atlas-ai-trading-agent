from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Callable

from app.trading.execution import ExecutionEngine
from app.trading.reporting import build_operator_health_report
from app.trading.runner import RunnerResult


logger = logging.getLogger(__name__)


class TradingOrchestrator:
    """
    Coordinates market collection and trading decisions.

    Responsibilities:
    - Collect market data.
    - Process each configured symbol through MarketTradingService.
    - Isolate symbol-level trading failures.
    - Maintain the polling loop.

    It does not own:
    - market data collection logic
    - strategy logic
    - risk management
    - execution
    - persistence
    """

    def __init__(
        self,
        *,
        collector,
        trading_service,
        strategies: dict[str, object],
        interval_seconds: int = 60,
        execution_engine: ExecutionEngine | None = None,
        health_log_interval_cycles: int = 1,
        market_status_writer: Callable[[Any], object] | None = None,
    ) -> None:
        if collector is None:
            raise ValueError("collector is required")

        if trading_service is None:
            raise ValueError("trading_service is required")

        if not strategies:
            raise ValueError(
                "strategy configuration is required"
            )

        if interval_seconds <= 0:
            raise ValueError(
                "interval_seconds must be greater than zero"
            )

        if health_log_interval_cycles < 1:
            raise ValueError(
                "health_log_interval_cycles must be at least 1"
            )

        self.collector = collector
        self.trading_service = trading_service
        self.strategies = strategies
        self.interval_seconds = interval_seconds
        self.health_log_interval_cycles = health_log_interval_cycles
        self.market_status_writer = market_status_writer

        candidate = getattr(
            getattr(
                getattr(trading_service, "coordinator", None),
                "runner",
                None,
            ),
            "execution_engine",
            None,
        )

        self.execution_engine = (
            execution_engine
            if execution_engine is not None
            else (candidate if isinstance(candidate, ExecutionEngine) else None)
        )

        self._cycle_count = 0
        self.last_market_collection_report = None

    async def run_once(
        self,
        *,
        timestamp: datetime | None = None,
    ) -> dict[str, RunnerResult]:
        """
        Execute exactly one market/trading cycle.
        """

        collection_report = await self.collector.collect_once()
        if (
            collection_report is not None
            and callable(getattr(collection_report, "to_dict", None))
            and hasattr(collection_report, "healthy")
        ):
            self.last_market_collection_report = collection_report
        else:
            self.last_market_collection_report = getattr(
                self.collector, "last_report", None
            )

        if (
            self.last_market_collection_report is not None
            and self.market_status_writer is not None
        ):
            try:
                self.market_status_writer(self.last_market_collection_report)
            except Exception:
                logger.exception(
                    "Could not persist market status snapshot (trading continues)"
                )

        if timestamp is None:
            timestamp = datetime.now(timezone.utc)

        results: dict[str, RunnerResult] = {}

        for symbol, strategy in self.strategies.items():
            try:
                results[symbol] = (
                    self.trading_service.process_symbol(
                        symbol=symbol,
                        strategy=strategy,
                        timestamp=timestamp,
                    )
                )

                result = results[symbol]

                rejected = (
                    result.action
                    in {"REJECT", "INTENT_FAILED", "RECONCILE_REQUIRED"}
                    or (
                        result.execution is not None
                        and not result.execution.result.success
                    )
                )

                if rejected:
                    logger.warning(
                        "Trading rejected/halted for %s: action=%s reason=%s",
                        symbol,
                        result.action,
                        result.reason,
                    )

            except asyncio.CancelledError:
                raise

            except Exception:
                logger.exception(
                    "Trading cycle failed for %s",
                    symbol,
                )

                results[symbol] = RunnerResult(
                    action="REJECT",
                    execution=None,
                    reason="trading service error",
                )

        # Periodic operator health logging (never interrupts trading).
        self._cycle_count += 1

        if (
            self.execution_engine is not None
            and self._cycle_count % self.health_log_interval_cycles == 0
        ):
            try:
                report = build_operator_health_report(
                    self.execution_engine,
                    evaluation_time=timestamp,
                    include_journal=False,
                    market_collection_report=self.last_market_collection_report,
                )

                log = logger.info if report.healthy else logger.warning
                market_data = getattr(report, "market_data", None)
                market_data_status = (
                    market_data.get("status", "UNKNOWN")
                    if isinstance(market_data, dict)
                    else "UNAVAILABLE"
                )
                market_data_summary = "unavailable"
                summary_method = getattr(
                    self.last_market_collection_report,
                    "format_summary",
                    None,
                )
                if callable(summary_method):
                    market_data_summary = summary_method()

                log(
                    "Operator health [cycle=%d healthy=%s]: cash=%.2f "
                    "spendable=%s equity=%s drawdown=%s halted=%s "
                    "positions=%d/%d market_data=%s market_summary=%s issues=%s",
                    self._cycle_count,
                    report.healthy,
                    report.cash,
                    report.spendable_cash,
                    report.portfolio_equity,
                    report.current_drawdown_pct,
                    report.halted,
                    report.open_position_count,
                    report.max_concurrent_positions,
                    market_data_status,
                    market_data_summary,
                    report.issues,
                )
            except Exception:
                logger.exception(
                    "Operator health report failed (trading continues)"
                )

        return results

    async def run(self) -> None:
        """
        Run the trading cycle continuously.
        """

        try:
            while True:
                await self.run_once()

                await asyncio.sleep(
                    self.interval_seconds
                )

        except asyncio.CancelledError:
            logger.info(
                "TradingOrchestrator stopped by cancellation."
            )
            return