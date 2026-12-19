from __future__ import annotations

import math

from app.market.models import Candle
from app.strategy.indicators import calculate_atr, calculate_sma
from app.strategy.models import TradingSignal


class DailyTrendAtrStrategy:
    """
    Deterministic LONG_ONLY daily SMA + ATR hysteresis strategy.

    Signals:
      - "LONG":  close > SMA + k * ATR
      - "CLOSE": close < SMA - k * ATR  (exit to CASH; never opens SHORT)
      - "FLAT":  inside hysteresis band, warmup, or fail-closed on invalid data
    """

    def __init__(
        self,
        *,
        sma_window: int = 50,
        atr_period: int = 14,
        hysteresis_atr_k: float = 0.5,
    ) -> None:
        if sma_window <= 0:
            raise ValueError("sma_window must be greater than zero")

        if atr_period <= 0:
            raise ValueError("atr_period must be greater than zero")

        if not math.isfinite(hysteresis_atr_k) or hysteresis_atr_k < 0:
            raise ValueError("hysteresis_atr_k must be finite and non-negative")

        self.sma_window = sma_window
        self.atr_period = atr_period
        self.hysteresis_atr_k = hysteresis_atr_k

    def generate_signal(
        self,
        *,
        symbol: str,
        candles: list[Candle],
    ) -> TradingSignal:
        if not candles:
            raise ValueError("candles cannot be empty")

        latest = candles[-1]

        if not math.isfinite(latest.close) or latest.close <= 0:
            raise ValueError("latest candle close must be greater than zero")

        closes = [candle.close for candle in candles]
        highs = [candle.high for candle in candles]
        lows = [candle.low for candle in candles]

        sma = calculate_sma(closes, self.sma_window)
        atr = calculate_atr(highs, lows, closes, self.atr_period)

        if (
            sma is None
            or atr is None
            or not math.isfinite(sma)
            or not math.isfinite(atr)
            or atr <= 0
        ):
            safe_atr = atr if (atr is not None and math.isfinite(atr)) else None
            return TradingSignal(
                symbol=symbol,
                side="FLAT",
                price=latest.close,
                timestamp=latest.timestamp,
                reason="daily_trend_atr warmup or invalid indicator",
                atr=safe_atr,
            )

        band_offset = self.hysteresis_atr_k * atr
        upper_band = sma + band_offset
        lower_band = sma - band_offset

        if latest.close > upper_band:
            return TradingSignal(
                symbol=symbol,
                side="LONG",
                price=latest.close,
                timestamp=latest.timestamp,
                reason="close above SMA + hysteresis ATR band",
                atr=atr,
            )

        if latest.close < lower_band:
            return TradingSignal(
                symbol=symbol,
                side="CLOSE",
                price=latest.close,
                timestamp=latest.timestamp,
                reason="close below SMA - hysteresis ATR band",
                atr=atr,
            )

        return TradingSignal(
            symbol=symbol,
            side="FLAT",
            price=latest.close,
            timestamp=latest.timestamp,
            reason="close inside SMA +/- hysteresis ATR band",
            atr=atr,
        )
