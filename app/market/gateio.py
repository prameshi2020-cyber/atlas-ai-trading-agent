from datetime import datetime, timezone

import httpx

from app.config.settings import DEFAULT_GATEIO_BASE_URL, parse_gateio_base_url, settings
from app.market.base import MarketDataProvider, _describe_error
from app.market.models import Candle, Ticker


class GateIoProvider(MarketDataProvider):
    """
    Gate.io v4 public spot market data provider.

    CLOSED-CANDLE GUARANTEE
    ------------------------
    Gate.io's /api/v4/spot/candlesticks endpoint returns the currently
    forming interval as its trailing row. For each candle with open
    timestamp `open_time_sec` and interval duration `duration_sec`, the
    last millisecond belonging to that interval is:

        close_time_ms = (open_time_sec + duration_sec) * 1000 - 1

    A candle is returned only when current UTC wall-clock time in
    milliseconds strictly exceeds `close_time_ms`. Still-forming candles
    are filtered out deterministically.
    """

    BASE_URL = DEFAULT_GATEIO_BASE_URL

    _TIMEFRAME_SECONDS: dict[str, int] = {
        "1m": 60,
        "5m": 300,
        "15m": 900,
        "30m": 1800,
        "1h": 3600,
        "4h": 14400,
        "8h": 28800,
        "1d": 86400,
        "7d": 604800,
    }

    _QUOTE_SUFFIXES: tuple[str, ...] = (
        "USDT",
        "USDC",
        "FDUSD",
        "BUSD",
        "BTC",
        "ETH",
        "USD",
    )

    _DEFAULT_HEADERS: dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": "ATLAS-MarketData/1.0",
    }

    def __init__(self, base_url: str | None = None) -> None:
        if base_url is not None:
            self.base_url = parse_gateio_base_url(base_url)
        elif self.BASE_URL != DEFAULT_GATEIO_BASE_URL:
            self.base_url = parse_gateio_base_url(self.BASE_URL)
        else:
            self.base_url = getattr(settings, "gateio_base_url", DEFAULT_GATEIO_BASE_URL)

    # -------------------------------------------------------------
    # Symbol and timeframe validation
    # -------------------------------------------------------------

    @classmethod
    def _interval_seconds(cls, timeframe: str) -> int:
        if timeframe not in cls._TIMEFRAME_SECONDS:
            supported = ", ".join(cls._TIMEFRAME_SECONDS.keys())
            raise ValueError(
                f"Unsupported timeframe {timeframe!r} for Gate.io; expected one of: {supported}"
            )
        return cls._TIMEFRAME_SECONDS[timeframe]

    @classmethod
    def _to_currency_pair(cls, symbol: str) -> str:
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError("symbol must be a non-empty string")
        cleaned = symbol.strip().upper()
        if "_" in cleaned:
            parts = cleaned.split("_")
            if len(parts) != 2 or not all(p.isalnum() for p in parts):
                raise ValueError(f"Invalid currency pair format: {symbol!r}")
            return cleaned

        if not cleaned.isalnum():
            raise ValueError(f"Invalid symbol format: {symbol!r}")

        for quote in cls._QUOTE_SUFFIXES:
            if cleaned.endswith(quote) and len(cleaned) > len(quote):
                base = cleaned[: -len(quote)]
                return f"{base}_{quote}"

        raise ValueError(f"Cannot map symbol {symbol!r} to a Gate.io currency_pair")

    # -------------------------------------------------------------
    # Closed-candle detection
    # -------------------------------------------------------------

    @classmethod
    def _is_candle_closed(
        cls,
        open_time_sec: int,
        timeframe: str,
        *,
        now: datetime | None = None,
    ) -> bool:
        duration_sec = cls._interval_seconds(timeframe)
        if now is None:
            now = datetime.now(timezone.utc)

        now_ms = int(now.timestamp() * 1000)
        close_time_ms = (open_time_sec + duration_sec) * 1000 - 1
        return now_ms > close_time_ms

    @staticmethod
    def _row_to_candle(symbol: str, timeframe: str, row: list) -> Candle:
        if len(row) < 7:
            raise ValueError(f"Malformed Gate.io candlestick row: {row!r}")

        open_time_sec = int(float(row[0]))
        close_price = float(row[2])
        high_price = float(row[3])
        low_price = float(row[4])
        open_price = float(row[5])
        base_volume = float(row[6])

        if min(open_price, high_price, low_price, close_price) <= 0:
            raise ValueError(f"Non-positive OHLC prices in Gate.io row: {row!r}")
        if high_price < max(open_price, close_price) or low_price > min(open_price, close_price):
            raise ValueError(f"Inconsistent OHLC bounds in Gate.io row: {row!r}")

        return Candle(
            symbol=symbol,
            timeframe=timeframe,
            open=open_price,
            high=high_price,
            low=low_price,
            close=close_price,
            volume=base_volume,
            timestamp=datetime.fromtimestamp(open_time_sec, tz=timezone.utc),
        )

    @classmethod
    def _closed_candles_from_rows(
        cls,
        symbol: str,
        timeframe: str,
        rows: list,
        *,
        now: datetime | None = None,
    ) -> list[Candle]:
        cls._interval_seconds(timeframe)

        by_open_ts: dict[int, Candle] = {}
        for row in rows:
            if not isinstance(row, (list, tuple)) or len(row) < 7:
                raise ValueError(f"Malformed Gate.io candlestick row: {row!r}")
            open_time_sec = int(float(row[0]))
            if cls._is_candle_closed(open_time_sec, timeframe, now=now):
                by_open_ts[open_time_sec] = cls._row_to_candle(symbol, timeframe, list(row))

        return [by_open_ts[ts] for ts in sorted(by_open_ts)]

    # -------------------------------------------------------------
    # Ticker
    # -------------------------------------------------------------

    async def get_ticker(self, symbol: str) -> Ticker:
        normalized_symbol = symbol.strip().upper()
        currency_pair = self._to_currency_pair(normalized_symbol)

        async with httpx.AsyncClient(
            base_url=self.base_url,
            headers=self._DEFAULT_HEADERS,
            timeout=10.0,
        ) as client:
            response = await client.get(
                "/api/v4/spot/tickers",
                params={"currency_pair": currency_pair},
            )
            response.raise_for_status()
            data = response.json()

        if not isinstance(data, list) or not data:
            raise ValueError(f"No ticker data returned for {normalized_symbol} ({currency_pair})")

        item = data[0]
        last_price = float(item["last"])
        if last_price <= 0:
            raise ValueError(f"Invalid ticker price for {normalized_symbol}: {last_price}")

        return Ticker(
            symbol=normalized_symbol,
            price=last_price,
            price_change_24h=float(item.get("change_percentage", 0.0)),
            high_24h=float(item.get("high_24h", last_price)),
            low_24h=float(item.get("low_24h", last_price)),
            volume_24h=float(item.get("base_volume", 0.0)),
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
        normalized_symbol = symbol.strip().upper()
        currency_pair = self._to_currency_pair(normalized_symbol)
        self._interval_seconds(timeframe)

        async with httpx.AsyncClient(
            base_url=self.base_url,
            headers=self._DEFAULT_HEADERS,
            timeout=10.0,
        ) as client:
            response = await client.get(
                "/api/v4/spot/candlesticks",
                params={
                    "currency_pair": currency_pair,
                    "interval": timeframe,
                    "limit": 2,
                },
            )
            response.raise_for_status()
            data = response.json()

        if not data:
            raise ValueError(f"No candle data returned for {normalized_symbol} {timeframe}")

        candles = self._closed_candles_from_rows(normalized_symbol, timeframe, data)
        if not candles:
            raise ValueError(
                f"No closed candle available yet for {normalized_symbol} "
                f"{timeframe}; the most recent interval is still forming."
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
        normalized_symbol = symbol.strip().upper()
        currency_pair = self._to_currency_pair(normalized_symbol)
        self._interval_seconds(timeframe)

        if limit < 1 or limit > 1000:
            raise ValueError("limit must be between 1 and 1000")

        fetch_limit = min(limit + 1, 1000)

        async with httpx.AsyncClient(
            base_url=self.base_url,
            headers=self._DEFAULT_HEADERS,
            timeout=15.0,
        ) as client:
            response = await client.get(
                "/api/v4/spot/candlesticks",
                params={
                    "currency_pair": currency_pair,
                    "interval": timeframe,
                    "limit": fetch_limit,
                },
            )
            response.raise_for_status()
            data = response.json()

        candles = self._closed_candles_from_rows(normalized_symbol, timeframe, data)
        return candles[-limit:]
