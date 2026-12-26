from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.config.settings import parse_timeframe
from app.database.models import load_candles
from app.trading.coordinator import TradingCoordinator
from app.trading.price_provider import timeframe_delta
from app.trading.runner import RunnerResult


class MarketTradingService:
    """
    Connects persisted market candles to the trading coordinator.

    Responsibilities:
    - Load candle history for a symbol.
    - Reject incomplete, future, or stale latest candles before strategy
      evaluation.
    - Pass fresh history to TradingCoordinator.
    - Return the coordinator's result.

    Freshness is measured from the latest candle's close time to the
    evaluation time. The default limit is one timeframe interval; startup
    passes the same explicit limit used by the execution mark-price guard.

    It does not own strategy, risk, execution, or market collection.
    """

    def __init__(
        self,
        *,
        candle_repository=None,
        coordinator: TradingCoordinator,
        timeframe: str = "1m",
        max_candle_age: timedelta | None = None,
    ) -> None:
        self.candle_repository = (
            candle_repository
            if candle_repository is not None
            else _DatabaseCandleRepository()
        )
        self.coordinator = coordinator
        self.timeframe = parse_timeframe(timeframe)
        self._timeframe_delta = timeframe_delta(self.timeframe)
        default_max_age = self._timeframe_delta
        if max_candle_age is None:
            self.max_candle_age = default_max_age
        elif (
            not isinstance(max_candle_age, timedelta)
            or max_candle_age <= timedelta(0)
        ):
            raise ValueError("max_candle_age must be a positive timedelta")
        else:
            self.max_candle_age = max_candle_age

    def process_symbol(
        self,
        *,
        symbol: str,
        strategy,
        timestamp: datetime,
    ) -> RunnerResult:
        candles = self.candle_repository.load_candles(
            symbol=symbol,
            timeframe=self.timeframe,
        )

        if not candles:
            return RunnerResult(
                action="REJECT",
                execution=None,
                reason="no candles available",
            )

        if (
            not isinstance(timestamp, datetime)
            or timestamp.tzinfo is None
            or timestamp.utcoffset() is None
        ):
            return RunnerResult(
                action="REJECT",
                execution=None,
                reason="evaluation timestamp must be timezone-aware",
            )

        latest_timestamp = getattr(candles[-1], "timestamp", None)
        if (
            not isinstance(latest_timestamp, datetime)
            or latest_timestamp.tzinfo is None
            or latest_timestamp.utcoffset() is None
        ):
            return RunnerResult(
                action="REJECT",
                execution=None,
                reason="latest candle timestamp must be timezone-aware",
            )

        evaluation_utc = timestamp.astimezone(timezone.utc)
        candle_close_time = (
            latest_timestamp.astimezone(timezone.utc)
            + self._timeframe_delta
        )
        if candle_close_time > evaluation_utc:
            return RunnerResult(
                action="REJECT",
                execution=None,
                reason="latest candle is not closed at evaluation time",
            )

        candle_age = evaluation_utc - candle_close_time
        if candle_age > self.max_candle_age:
            return RunnerResult(
                action="REJECT",
                execution=None,
                reason=(
                    "stale candles: latest closed candle age "
                    f"{candle_age.total_seconds():.1f}s exceeds "
                    f"limit {self.max_candle_age.total_seconds():.1f}s"
                ),
            )

        return self.coordinator.process_candles(
            symbol=symbol,
            candles=candles,
            strategy=strategy,
            timestamp=timestamp,
        )


class _DatabaseCandleRepository:
    def load_candles(
        self,
        *,
        symbol: str,
        timeframe: str,
    ):
        return load_candles(
            symbol=symbol,
            timeframe=timeframe,
        )