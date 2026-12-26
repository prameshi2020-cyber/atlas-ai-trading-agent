from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from app.config.settings import parse_timeframe
from app.database.models import load_candles, save_candle, save_ticker
from app.market.base import MarketDataProvider


logger = logging.getLogger(__name__)
_SECRET_VALUE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|token|secret|signature|password|authorization)=([^&\s]+)"
)


def _sanitize_error_text(value: Any) -> str:
    message = " ".join(str(value).split())
    message = _SECRET_VALUE.sub(r"\1=[REDACTED]", message)
    return message[:240]


def _error_text(exc: Exception) -> str:
    message = _sanitize_error_text(str(exc)) or type(exc).__name__
    return f"{type(exc).__name__}: {message}"


@dataclass(frozen=True, slots=True)
class FeedCollectionReport:
    feed: str
    requested_symbols: tuple[str, ...]
    received_symbols: tuple[str, ...]
    saved_symbols: tuple[str, ...]
    missing_symbols: tuple[str, ...]
    unexpected_symbols: tuple[str, ...]
    duplicate_symbols: tuple[str, ...]
    fetch_errors: dict[str, str]
    save_errors: dict[str, str]
    provider_error: str | None

    @property
    def healthy(self) -> bool:
        return (
            self.provider_error is None
            and not self.missing_symbols
            and not self.unexpected_symbols
            and not self.duplicate_symbols
            and not self.fetch_errors
            and not self.save_errors
        )

    @property
    def status(self) -> str:
        if self.healthy:
            return "HEALTHY"
        if not self.saved_symbols:
            return "FAILED"
        return "PARTIAL"

    def to_dict(self) -> dict[str, Any]:
        return {
            "feed": self.feed,
            "status": self.status,
            "healthy": self.healthy,
            "requested_symbols": list(self.requested_symbols),
            "received_symbols": list(self.received_symbols),
            "saved_symbols": list(self.saved_symbols),
            "missing_symbols": list(self.missing_symbols),
            "unexpected_symbols": list(self.unexpected_symbols),
            "duplicate_symbols": list(self.duplicate_symbols),
            "fetch_errors": dict(self.fetch_errors),
            "save_errors": dict(self.save_errors),
            "provider_error": self.provider_error,
        }


@dataclass(frozen=True, slots=True)
class MarketCollectionReport:
    started_at: datetime
    completed_at: datetime
    timeframe: str
    tickers: FeedCollectionReport
    candles: FeedCollectionReport

    @property
    def healthy(self) -> bool:
        return self.tickers.healthy and self.candles.healthy

    @property
    def status(self) -> str:
        if self.healthy:
            return "HEALTHY"
        if not self.tickers.saved_symbols and not self.candles.saved_symbols:
            return "FAILED"
        return "PARTIAL"

    @property
    def duration_seconds(self) -> float:
        return max(0.0, (self.completed_at - self.started_at).total_seconds())

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "healthy": self.healthy,
            "started_at": self.started_at.isoformat(),
            "completed_at": self.completed_at.isoformat(),
            "duration_seconds": self.duration_seconds,
            "timeframe": self.timeframe,
            "tickers": self.tickers.to_dict(),
            "candles": self.candles.to_dict(),
        }

    def format_summary(self) -> str:
        def describe(feed: FeedCollectionReport) -> str:
            missing = ",".join(feed.missing_symbols) or "-"
            saved = len(feed.saved_symbols)
            requested = len(feed.requested_symbols)
            errors = len(feed.fetch_errors) + len(feed.save_errors)
            if feed.provider_error:
                errors += 1
            detail_items = [
                f"{symbol}: {error}"
                for symbol, error in list(feed.fetch_errors.items())[:2]
            ]
            detail_items.extend(
                f"{symbol} save: {error}"
                for symbol, error in list(feed.save_errors.items())[:2]
            )
            if feed.provider_error:
                detail_items.append(f"provider: {feed.provider_error}")
            details = " | ".join(detail_items)
            return (
                f"{feed.feed}={feed.status} saved={saved}/{requested} "
                f"missing={missing} errors={errors}"
                + (f" details=[{details}]" if details else "")
            )

        return (
            f"Market collection {self.status} "
            f"({self.duration_seconds:.2f}s): "
            f"{describe(self.tickers)} | {describe(self.candles)}"
        )


class MarketCollector:
    """
    Collect ticker and closed-candle data and retain an inspectable result
    for every polling cycle.

    Per-symbol provider errors are preserved when the provider implements
    the detailed-fetch contract. Legacy providers remain supported; for
    those, missing symbols are reported without inventing an error cause.
    Collection failures are diagnostic data and do not raise into the
    trading loop. Cancellation always propagates.
    """

    def __init__(
        self,
        provider: MarketDataProvider,
        symbols: list[str],
        interval_seconds: int = 60,
        *,
        timeframe: str = "1m",
    ) -> None:
        if provider is None:
            raise ValueError("provider is required")
        if not symbols:
            raise ValueError("symbols cannot be empty")
        if isinstance(interval_seconds, bool) or not isinstance(interval_seconds, int) or interval_seconds <= 0:
            raise ValueError("interval_seconds must be a positive integer")

        if any(not isinstance(symbol, str) or not symbol.strip() for symbol in symbols):
            raise ValueError("symbols must contain non-empty strings")
        normalized = [symbol.strip().upper() for symbol in symbols]
        if len(set(normalized)) != len(normalized):
            raise ValueError("symbols must be unique")

        self.provider = provider
        self.symbols = normalized
        self.interval_seconds = interval_seconds
        self.timeframe = parse_timeframe(timeframe)
        self.last_report: MarketCollectionReport | None = None

    async def _collect_feed(
        self,
        *,
        feed: str,
        detailed_method: str,
        legacy_method: str,
        save: Callable[[Any], None],
    ) -> FeedCollectionReport:
        received: list[str] = []
        saved: list[str] = []
        unexpected: set[str] = set()
        duplicates: set[str] = set()
        fetch_errors: dict[str, str] = {}
        save_errors: dict[str, str] = {}
        provider_error: str | None = None
        expected = set(self.symbols)

        try:
            detailed = getattr(self.provider, detailed_method, None)
            if callable(detailed):
                records, errors = await detailed(
                    self.symbols,
                    **({"timeframe": self.timeframe} if feed == "candles" else {}),
                )
                for symbol, error in errors.items():
                    normalized_error_symbol = (
                        symbol.strip().upper() if isinstance(symbol, str) else ""
                    )
                    if normalized_error_symbol not in expected:
                        unexpected.add(normalized_error_symbol or "<invalid-error-key>")
                        continue
                    fetch_errors[normalized_error_symbol] = _sanitize_error_text(error)
            else:
                legacy = getattr(self.provider, legacy_method)
                if feed == "candles":
                    records = await legacy(self.symbols, timeframe=self.timeframe)
                else:
                    records = await legacy(self.symbols)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            records = []
            provider_error = _error_text(exc)
            logger.error("Failed to collect %s: %s", feed, provider_error)

        seen_symbols: set[str] = set()
        received_symbols: set[str] = set()
        saved_symbols: set[str] = set()
        seen_candle_keys: set[tuple[str, str, datetime]] = set()

        for record in records or []:
            symbol_value = getattr(record, "symbol", None)
            symbol = symbol_value.strip().upper() if isinstance(symbol_value, str) else ""
            if not symbol:
                fetch_errors["<invalid-record>"] = "provider returned a record without a valid symbol"
                continue
            if symbol not in expected:
                unexpected.add(symbol)
                continue

            if feed == "candles":
                seen_symbols.add(symbol)
                received_symbols.add(symbol)
                record_timeframe = getattr(record, "timeframe", None)
                if record_timeframe != self.timeframe:
                    fetch_errors[symbol] = (
                        f"unexpected timeframe: {record_timeframe!r}; expected {self.timeframe!r}"
                    )
                    continue

                candle_timestamp = getattr(record, "timestamp", None)
                if (
                    not isinstance(candle_timestamp, datetime)
                    or candle_timestamp.tzinfo is None
                    or candle_timestamp.utcoffset() is None
                ):
                    fetch_errors[symbol] = "candle timestamp must be timezone-aware"
                    continue

                candle_key = (
                    symbol,
                    record_timeframe,
                    candle_timestamp.astimezone(timezone.utc),
                )
                if candle_key in seen_candle_keys:
                    duplicates.add(symbol)
                    continue
                seen_candle_keys.add(candle_key)
            else:
                if symbol in seen_symbols:
                    duplicates.add(symbol)
                    continue
                seen_symbols.add(symbol)
                received_symbols.add(symbol)

            try:
                save(record)
                saved_symbols.add(symbol)
                if feed == "tickers":
                    logger.info("Collected %s ticker: $%.2f", symbol, record.price)
                else:
                    logger.info(
                        "Collected %s %s candle: O=%.2f H=%.2f L=%.2f C=%.2f V=%.2f",
                        symbol,
                        record_timeframe,
                        record.open,
                        record.high,
                        record.low,
                        record.close,
                        record.volume,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                save_errors[symbol] = _error_text(exc)
                logger.error(
                    "Failed to save %s for %s: %s",
                    feed,
                    symbol,
                    save_errors[symbol],
                )

        if provider_error is None:
            for symbol in self.symbols:
                if symbol not in seen_symbols and symbol not in fetch_errors:
                    fetch_errors[symbol] = "provider returned no record for this symbol"

        report = FeedCollectionReport(
            feed=feed,
            requested_symbols=tuple(self.symbols),
            received_symbols=tuple(sorted(received_symbols)),
            saved_symbols=tuple(sorted(saved_symbols)),
            missing_symbols=tuple(sorted(expected - seen_symbols)),
            unexpected_symbols=tuple(sorted(unexpected)),
            duplicate_symbols=tuple(sorted(duplicates)),
            fetch_errors=dict(sorted(fetch_errors.items())),
            save_errors=dict(sorted(save_errors.items())),
            provider_error=provider_error,
        )

        for symbol, error in report.fetch_errors.items():
            logger.warning("Market %s fetch issue for %s: %s", feed, symbol, error)
        for symbol, error in report.save_errors.items():
            logger.error("Market %s persistence issue for %s: %s", feed, symbol, error)

        return report

    async def collect_once(self) -> MarketCollectionReport:
        started_at = datetime.now(timezone.utc)

        tickers = await self._collect_feed(
            feed="tickers",
            detailed_method="get_tickers_detailed",
            legacy_method="get_tickers",
            save=save_ticker,
        )
        candles = await self._collect_feed(
            feed="candles",
            detailed_method="get_candles_detailed",
            legacy_method="get_candles",
            save=save_candle,
        )

        report = MarketCollectionReport(
            started_at=started_at,
            completed_at=datetime.now(timezone.utc),
            timeframe=self.timeframe,
            tickers=tickers,
            candles=candles,
        )
        self.last_report = report

        log = logger.info if report.healthy else logger.warning
        log(report.format_summary())
        return report

    async def run(self) -> None:
        try:
            while True:
                await self.collect_once()
                await asyncio.sleep(self.interval_seconds)
        except asyncio.CancelledError:
            logger.info("MarketCollector stopped by cancellation.")
            return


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
