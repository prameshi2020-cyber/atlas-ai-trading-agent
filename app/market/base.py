from abc import ABC, abstractmethod
import re

from app.market.models import Ticker, Candle


_SECRET_VALUE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|token|secret|signature|password|authorization)=([^&\s]+)"
)


def _describe_error(exc: Exception) -> str:
    message = " ".join(str(exc).split())
    if not message:
        message = type(exc).__name__
    message = _SECRET_VALUE.sub(r"\1=[REDACTED]", message)
    return f"{type(exc).__name__}: {message[:240]}"


class MarketDataProvider(ABC):

    @abstractmethod
    async def get_ticker(self, symbol: str) -> Ticker:
        """Return the latest ticker for a symbol."""
        raise NotImplementedError

    async def get_tickers(self, symbols: list[str]) -> list[Ticker]:
        """Return successful ticker results for the provided symbols."""
        results: list[Ticker] = []
        for symbol in symbols:
            try:
                results.append(await self.get_ticker(symbol))
            except Exception:
                continue
        return results

    async def get_tickers_detailed(
        self,
        symbols: list[str],
    ) -> tuple[list[Ticker], dict[str, str]]:
        """
        Fetch tickers and preserve the most specific available failures.

        The default path calls get_ticker per symbol. If a provider overrides
        get_tickers, its batch path is preserved and missing-symbol causes are
        marked unknown. Override this method to expose exact per-symbol errors
        from an optimized batch implementation.
        """
        if type(self).get_tickers is not MarketDataProvider.get_tickers:
            try:
                records = await self.get_tickers(symbols)
            except Exception as exc:
                message = _describe_error(exc)
                return [], {symbol: message for symbol in symbols}
            received = {
                record.symbol.strip().upper()
                for record in records
                if isinstance(getattr(record, "symbol", None), str)
            }
            errors = {
                symbol: "provider returned no record for this symbol (cause unavailable)"
                for symbol in symbols
                if symbol.upper() not in received
            }
            return records, errors

        results: list[Ticker] = []
        errors: dict[str, str] = {}
        for symbol in symbols:
            try:
                results.append(await self.get_ticker(symbol))
            except Exception as exc:
                errors[symbol] = _describe_error(exc)
        return results, errors

    async def get_candle(self, symbol: str, timeframe: str = "1m") -> Candle:
        """Return the latest candle for a symbol and timeframe."""
        raise NotImplementedError

    async def get_candles(
        self,
        symbols: list[str],
        timeframe: str = "1m",
    ) -> list[Candle]:
        """Return successful latest-candle results for the requested symbols."""
        results: list[Candle] = []
        for symbol in symbols:
            try:
                results.append(await self.get_candle(symbol, timeframe))
            except Exception:
                continue
        return results

    async def get_candles_detailed(
        self,
        symbols: list[str],
        timeframe: str = "1m",
    ) -> tuple[list[Candle], dict[str, str]]:
        """
        Fetch latest candles and preserve the most specific available errors.

        The default path calls get_candle per symbol. If a provider overrides
        get_candles, its batch path is preserved so providers may return more
        than one candle per symbol. Missing-symbol causes are unknown unless
        the provider overrides this method to expose per-symbol errors.
        """
        if type(self).get_candles is not MarketDataProvider.get_candles:
            try:
                records = await self.get_candles(symbols, timeframe)
            except Exception as exc:
                message = _describe_error(exc)
                return [], {symbol: message for symbol in symbols}
            received = {
                record.symbol.strip().upper()
                for record in records
                if isinstance(getattr(record, "symbol", None), str)
            }
            errors = {
                symbol: "provider returned no record for this symbol (cause unavailable)"
                for symbol in symbols
                if symbol.upper() not in received
            }
            return records, errors

        results: list[Candle] = []
        errors: dict[str, str] = {}
        for symbol in symbols:
            try:
                results.append(await self.get_candle(symbol, timeframe))
            except Exception as exc:
                errors[symbol] = _describe_error(exc)
        return results, errors
