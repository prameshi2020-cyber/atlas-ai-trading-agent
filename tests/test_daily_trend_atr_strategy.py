from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.market.models import Candle
from app.strategy.daily_trend_atr import DailyTrendAtrStrategy


def _make_candles(closes: list[float], spread: float = 2.0) -> list[Candle]:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    out: list[Candle] = []
    for idx, close in enumerate(closes):
        out.append(
            Candle(
                symbol="BTCUSDT",
                timeframe="1d",
                timestamp=start + timedelta(days=idx),
                open=close,
                high=close + spread,
                low=max(0.01, close - spread),
                close=close,
                volume=100.0,
            )
        )
    return out


def test_warmup_fails_closed_to_flat() -> None:
    strategy = DailyTrendAtrStrategy(sma_window=50, atr_period=14, hysteresis_atr_k=0.5)
    candles = _make_candles([100.0] * 49)
    sig = strategy.generate_signal(symbol="BTCUSDT", candles=candles)
    assert sig.side == "FLAT"


def test_long_signal_above_upper_band() -> None:
    strategy = DailyTrendAtrStrategy(sma_window=5, atr_period=3, hysteresis_atr_k=0.5)
    candles = _make_candles([100.0, 100.0, 100.0, 100.0, 120.0], spread=2.0)
    sig = strategy.generate_signal(symbol="BTCUSDT", candles=candles)
    assert sig.side == "LONG"
    assert sig.atr is not None and sig.atr > 0


def test_close_signal_below_lower_band_never_short() -> None:
    strategy = DailyTrendAtrStrategy(sma_window=5, atr_period=3, hysteresis_atr_k=0.5)
    candles = _make_candles([100.0, 100.0, 100.0, 100.0, 80.0], spread=2.0)
    sig = strategy.generate_signal(symbol="BTCUSDT", candles=candles)
    assert sig.side == "CLOSE"
    assert sig.side != "SHORT"


def test_inside_hysteresis_band_returns_flat() -> None:
    strategy = DailyTrendAtrStrategy(sma_window=5, atr_period=3, hysteresis_atr_k=0.5)
    candles = _make_candles([100.0, 100.0, 100.0, 100.0, 100.5], spread=2.0)
    sig = strategy.generate_signal(symbol="BTCUSDT", candles=candles)
    assert sig.side == "FLAT"


def test_zero_atr_fails_closed_to_flat() -> None:
    strategy = DailyTrendAtrStrategy(sma_window=5, atr_period=3, hysteresis_atr_k=0.5)
    candles = _make_candles([100.0] * 6, spread=0.0)
    sig = strategy.generate_signal(symbol="BTCUSDT", candles=candles)
    assert sig.side == "FLAT"


def test_invalid_params_raise() -> None:
    with pytest.raises(ValueError):
        DailyTrendAtrStrategy(sma_window=0)
    with pytest.raises(ValueError):
        DailyTrendAtrStrategy(atr_period=0)
    with pytest.raises(ValueError):
        DailyTrendAtrStrategy(hysteresis_atr_k=-0.1)

def test_runner_close_integration_immediate_and_deferred() -> None:
    from app.strategy.models import TradingSignal
    from app.strategy.stop_policy import StopPolicy
    from app.trading.bootstrap import create_paper_trading_engine
    from app.trading.runner import PaperTradingRunner

    class _StubStrategy:
        def __init__(self, side: str, atr: float = 2.0) -> None:
            self.side = side
            self.atr = atr

        def generate_signal(self, *, symbol: str, candles: list[Candle]) -> TradingSignal:
            latest = candles[-1]
            return TradingSignal(
                symbol=symbol,
                side=self.side,  # type: ignore[arg-type]
                price=latest.close,
                timestamp=latest.timestamp,
                reason="stub",
                atr=self.atr,
            )

    t0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
    t1 = t0 + timedelta(days=1)
    t2 = t0 + timedelta(days=2)

    c0 = Candle(
        symbol="BTCUSDT",
        timeframe="1d",
        timestamp=t0,
        open=100.0,
        high=102.0,
        low=98.0,
        close=100.0,
        volume=1000.0,
    )
    c1 = Candle(
        symbol="BTCUSDT",
        timeframe="1d",
        timestamp=t1,
        open=101.0,
        high=104.0,
        low=100.0,
        close=103.0,
        volume=1000.0,
    )
    c2 = Candle(
        symbol="BTCUSDT",
        timeframe="1d",
        timestamp=t2,
        open=105.0,
        high=108.0,
        low=102.0,
        close=104.0,
        volume=1000.0,
    )

    # --- Immediate path: CLOSE with no open position -> HOLD ---
    imm_engine = create_paper_trading_engine(initial_cash=10000.0, fee_rate=0.001, timeframe="1d")
    imm_runner = PaperTradingRunner(
        execution_engine=imm_engine,
        stop_policy=StopPolicy(atr_multiplier=2.0),
        defer_execution=False,
    )
    res_imm_no_pos = imm_runner.process_candles(
        symbol="BTCUSDT",
        candles=[c0],
        strategy=_StubStrategy("CLOSE"),
        timestamp=t0,
    )
    assert res_imm_no_pos.action == "HOLD"

    # --- Immediate path: open LONG then CLOSE -> closes without opening SHORT ---
    imm_runner.process_candles(
        symbol="BTCUSDT",
        candles=[c0],
        strategy=_StubStrategy("LONG"),
        timestamp=t0,
    )
    assert imm_engine.position_manager.has_position("BTCUSDT")
    res_imm_close = imm_runner.process_candles(
        symbol="BTCUSDT",
        candles=[c0, c1],
        strategy=_StubStrategy("CLOSE"),
        timestamp=t1,
    )
    assert res_imm_close.action == "CLOSE"
    assert not imm_engine.position_manager.has_position("BTCUSDT")

    # --- Deferred path: CLOSE with no open position -> HOLD ---
    def_engine = create_paper_trading_engine(initial_cash=10000.0, fee_rate=0.001, timeframe="1d")
    def_runner = PaperTradingRunner(
        execution_engine=def_engine,
        stop_policy=StopPolicy(atr_multiplier=2.0),
        defer_execution=True,
    )
    res_def_no_pos = def_runner.process_candles(
        symbol="BTCUSDT",
        candles=[c0],
        strategy=_StubStrategy("CLOSE"),
        timestamp=t0,
    )
    assert res_def_no_pos.action == "HOLD"

    # --- Deferred path: LONG intent on c0 executes at c1.open ---
    def_runner.process_candles(
        symbol="BTCUSDT",
        candles=[c0],
        strategy=_StubStrategy("LONG"),
        timestamp=t0,
    )
    res_open = def_runner.process_candles(
        symbol="BTCUSDT",
        candles=[c0, c1],
        strategy=_StubStrategy("LONG"),
        timestamp=t1,
    )
    assert res_open.action in {"INTENT_EXECUTED", "HOLD"}
    assert def_engine.position_manager.has_position("BTCUSDT")

    # --- Deferred path: CLOSE intent on c1 executes at c2.open -> flat (no SHORT) ---
    res_close_intent = def_runner.process_candles(
        symbol="BTCUSDT",
        candles=[c0, c1],
        strategy=_StubStrategy("CLOSE"),
        timestamp=t1,
    )
    assert res_close_intent.action == "PERSISTED_INTENT"

    res_closed = def_runner.process_candles(
        symbol="BTCUSDT",
        candles=[c0, c1, c2],
        strategy=_StubStrategy("CLOSE"),
        timestamp=t2,
    )
    assert res_closed.action in {"INTENT_EXECUTED", "CLOSE"}
    assert not def_engine.position_manager.has_position("BTCUSDT")
