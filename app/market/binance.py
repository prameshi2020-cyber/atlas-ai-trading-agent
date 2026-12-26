from datetime import datetime, timezone
import logging
import math

import httpx

logger = logging.getLogger(__name__)

from app.config.settings import DEFAULT_BINANCE_BASE_URL, parse_binance_base_url, settings
from app.market.base import MarketDataProvider, _describe_error
from app.market.models import Ticker, Candle


class BinanceProvider(MarketDataProvider):
    """
    Binance US market data provider.

    CLOSED-CANDLE GUARANTEE
    ------------------------
    Binance's /api/v3/klines endpoint, when queried without an
    explicit endTime, includes the currently-forming (not yet closed)
    interval as its most recent entry. If that in-progress candle
    were returned as-is, its high/low/close would keep changing after
    the fact -- it is not a real, reproducible closed bar, and using
    it for indicators or signals would be unsound.

    This provider parses each kline's close_time (the 7th field,
    index 6) and only ever returns candles whose close_time has
    fully elapsed relative to the current UTC wall-clock time. A
    still-forming candle is filtered out, never silently substituted
    or returned as if it were closed.
    """

    BASE_URL = DEFAULT_BINANCE_BASE_URL

    def __init__(self, base_url: str | None = None) -> None:
        if base_url is not None:
            self.base_url = parse_binance_base_url(base_url)
        elif self.BASE_URL != DEFAULT_BINANCE_BASE_URL:
            self.base_url = parse_binance_base_url(self.BASE_URL)
        else:
            self.base_url = getattr(settings, "binance_base_url", DEFAULT_BINANCE_BASE_URL)

    # -------------------------------------------------------------
    # Closed-candle detection
    # -------------------------------------------------------------

    @staticmethod
    def _is_kline_closed(close_time_ms: int, *, now: datetime | None = None) -> bool:
        """
        A Binance kline's close_time is the last millisecond that is
        still inside that interval (open_time + interval_duration -
        1ms). The candle is only guaranteed final once wall-clock
        time has fully passed that instant.
        """
        if now is None:
            now = datetime.now(timezone.utc)

        now_ms = int(now.timestamp() * 1000)

        return now_ms > close_time_ms

    @staticmethod
    def _kline_to_candle(symbol: str, timeframe: str, k: list) -> Candle:
        open_time_ms = int(k[0])
        open_price = float(k[1])
        high_price = float(k[2])
        low_price = float(k[3])
        close_price = float(k[4])
        volume = float(k[5])

        prices = (open_price, high_price, low_price, close_price)
        if not all(math.isfinite(p) and p > 0.0 for p in prices):
            raise ValueError(
                f"invalid non-positive or non-finite OHLC for {symbol} "
                f"({timeframe}): kline={k!r}"
            )

        if high_price < max(open_price, close_price) or low_price > min(
            open_price, close_price
        ):
            raise ValueError(
                f"inconsistent OHLC for {symbol} ({timeframe}): "
                f"O={open_price}, H={high_price}, L={low_price}, C={close_price}"
            )

        if not math.isfinite(volume) or volume < 0.0:
            raise ValueError(
                f"invalid volume for {symbol} ({timeframe}): volume={volume!r}"
            )

        return Candle(
            symbol=symbol,
            timeframe=timeframe,
            open=open_price,
            high=high_price,
            low=low_price,
            close=close_price,
            volume=volume,
            timestamp=datetime.fromtimestamp(
                open_time_ms / 1000.0,
                tz=timezone.utc,
            ),
        )

    @classmethod
    def _closed_candles_from_klines(
        cls,
        symbol: str,
        timeframe: str,
        klines: list,
        *,
        now: datetime | None = None,
    ) -> list[Candle]:
        """
        Convert raw Binance kline rows into Candle objects, dropping
        any kline whose interval has not fully closed yet or whose
        OHLC/volume values are invalid. Order is preserved (Binance
        returns klines oldest-first).

        This is a pure function (no network I/O) so it can be unit
        tested deterministically without hitting the live API.
        """
        valid_candles: list[Candle] = []

        for k in klines:
            try:
                if not cls._is_kline_closed(int(k[6]), now=now):
                    continue
                valid_candles.append(cls._kline_to_candle(symbol, timeframe, k))
            except (ValueError, TypeError, IndexError) as exc:
                logger.warning(
                    "Skipping invalid kline for %s (%s): %s",
                    symbol,
                    timeframe,
                    exc,
                )

        return valid_candles

    # -------------------------------------------------------------
    # Ticker
    # -------------------------------------------------------------

    async def get_ticker(self, symbol: str) -> Ticker:
        symbol = symbol.upper()

        async with httpx.AsyncClient(
            base_url=self.base_url,
            timeout=10.0,
        ) as client:
            response = await client.get(
                "/api/v3/ticker/24hr",
                params={"symbol": symbol},
            )

            response.raise_for_status()
            data = response.json()

        return Ticker(
            symbol=data["symbol"],
            price=float(data["lastPrice"]),
            price_change_24h=float(data["priceChangePercent"]),
            high_24h=float(data["highPrice"]),
            low_24h=float(data["lowPrice"]),
            volume_24h=float(data["volume"]),
            timestamp=datetime.now(timezone.utc),
        )

    # -------------------------------------------------------------
    # Latest candle
    # -------------------------------------------------------------

    async def get_candle(
        self,
        symbol: str,
        timeframe: str = "1m",
    ) -> Candle:
        """
        Return the most recent CLOSED candle for `symbol`/`timeframe`.

        Requests 2 klines (not 1): Binance's most recent kline is
        typically still forming, so a buffer row is needed to reach
        the last genuinely closed one. Raises ValueError, rather than
        silently returning stale or incomplete data, if no closed
        candle is available in the response.
        """
        symbol = symbol.upper()

        async with httpx.AsyncClient(
            base_url=self.base_url,
            timeout=10.0,
        ) as client:
            response = await client.get(
                "/api/v3/klines",
                params={
                    "symbol": symbol,
                    "interval": timeframe,
                    "limit": 2,
                },
            )

            response.raise_for_status()
            data = response.json()

        if not data:
            raise ValueError(
                f"No candle data returned for {symbol} {timeframe}"
            )

        candles = self._closed_candles_from_klines(symbol, timeframe, data)

        if not candles:
            raise ValueError(
                f"No closed candle available yet for {symbol} "
                f"{timeframe}; the most recent interval is still "
                f"forming."
            )

        return candles[-1]

    async def get_candles_detailed(
        self,
        symbols: list[str],
        timeframe: str = "1m",
    ) -> tuple[list[Candle], dict[str, str]]:
        results: list[Candle] = []
        errors: dict[str, str] = {}
        for symbol in symbols:
            try:
                results.append(await self.get_candle(symbol, timeframe))
            except Exception as exc:
                errors[symbol] = _describe_error(exc)
        return results, errors

    async def get_candles(
        self,
        symbols: list[str],
        timeframe: str = "1m",
    ) -> list[Candle]:
        results: list[Candle] = []

        for symbol in symbols:
            try:
                candle = await self.get_candle(symbol, timeframe)
                results.append(candle)
            except Exception:
                continue

        return results

    # -------------------------------------------------------------
    # Historical candles
    # -------------------------------------------------------------

    async def get_historical_candles(
        self,
        symbol: str,
        timeframe: str = "1m",
        limit: int = 500,
    ) -> list[Candle]:
        """
        Fetch up to `limit` historical, fully CLOSED OHLCV candles
        from Binance US.

        Binance allows a maximum of 1000 klines per request and its
        most recent kline is typically still forming. To still return
        up to `limit` closed candles, this requests one extra kline
        as a buffer and drops any still-forming trailing entry.

        If `limit` is already 1000 (Binance's hard per-request cap),
        there is no room for that buffer row; in that edge case this
        may return fewer than `limit` candles rather than ever
        returning an incomplete one.
        """
        symbol = symbol.upper()

        if limit < 1 or limit > 1000:
            raise ValueError("limit must be between 1 and 1000")

        fetch_limit = min(limit + 1, 1000)

        async with httpx.AsyncClient(
            base_url=self.base_url,
            timeout=15.0,
        ) as client:
            response = await client.get(
                "/api/v3/klines",
                params={
                    "symbol": symbol,
                    "interval": timeframe,
                    "limit": fetch_limit,
                },
            )

            response.raise_for_status()
            data = response.json()

        candles = self._closed_candles_from_klines(symbol, timeframe, data)

        # Keep only the most recent `limit` closed candles.
        return candles[-limit:]
