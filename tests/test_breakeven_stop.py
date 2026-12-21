from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.trading.models import Position
from app.trading.runner import PaperTradingRunner, RunnerResult


class _FakePositionManager:
    def __init__(self, position: Position | None = None) -> None:
        self._positions: dict[str, Position] = {}
        self.stop_updates: list[tuple[str, float]] = []
        if position is not None:
            self._positions[position.symbol] = position

    def has_position(self, symbol: str) -> bool:
        return symbol in self._positions

    def get_position(self, symbol: str) -> Position | None:
        return self._positions.get(symbol)

    def update_stop_price(self, symbol: str, stop_price: float) -> Position:
        pos = self._positions[symbol]
        pos.stop_price = float(stop_price)
        self.stop_updates.append((symbol, float(stop_price)))
        return pos


class _FakeStopPolicy:
    def calculate(self, *, side: str, entry_price: float, atr: float) -> float:
        return entry_price - atr if side == "LONG" else entry_price + atr

    def is_triggered(self, *, side: str, stop_price: float, high: float, low: float) -> bool:
        return low <= stop_price if side == "LONG" else high >= stop_price


class _FlatStrategy:
    def generate_signal(self, *, symbol: str, candles) -> SimpleNamespace:
        return SimpleNamespace(side="FLAT", price=0.0, atr=None)


def _candle(ts: datetime, o: float, h: float, l: float, c: float) -> SimpleNamespace:
    return SimpleNamespace(
        symbol="BTCUSDT",
        timeframe="5m",
        timestamp=ts,
        open=o,
        high=h,
        low=l,
        close=c,
        volume=1.0,
    )


def _make_runner(
    position: Position,
    *,
    trigger_r: float = 0.0,
    buffer_bps: float = 0.0,
    defer_execution: bool = False,
) -> tuple[PaperTradingRunner, _FakePositionManager, list[dict]]:
    pm = _FakePositionManager(position)
    runner = PaperTradingRunner(
        execution_engine=SimpleNamespace(position_manager=pm),
        stop_policy=_FakeStopPolicy(),
        defer_execution=defer_execution,
        breakeven_trigger_r=trigger_r,
        breakeven_buffer_bps=buffer_bps,
    )
    closes: list[dict] = []

    def fake_close(*, symbol: str, exit_price: float, timestamp: datetime, exit_reason: str, **kwargs):
        closes.append({"symbol": symbol, "exit_price": exit_price, "exit_reason": exit_reason})
        pm._positions.pop(symbol, None)
        return RunnerResult(
            action="CLOSE",
            execution=SimpleNamespace(result=SimpleNamespace(success=True, replayed=False), trade_id="t1"),
            reason=exit_reason,
        )

    runner.close = fake_close  # type: ignore[method-assign]
    return runner, pm, closes


def test_zero_config_leaves_stop_price_unchanged() -> None:
    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    pos = Position(symbol="BTCUSDT", side="LONG", quantity=1.0, entry_price=100.0, entry_time=t0, stop_price=96.0)
    runner, pm, _ = _make_runner(pos, trigger_r=0.0, buffer_bps=25.0)

    runner.process_candles(
        symbol="BTCUSDT",
        candles=[_candle(t0 + timedelta(minutes=5), 100.0, 110.0, 99.5, 108.0)],
        strategy=_FlatStrategy(),
        timestamp=t0 + timedelta(minutes=5),
    )

    assert pos.stop_price == 96.0
    assert pm.stop_updates == []


def test_long_breakeven_triggers_with_fee_buffer() -> None:
    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    # entry=100, stop=96 -> initial_risk=4. trigger_r=0.75 -> trigger=103.0
    pos = Position(symbol="BTCUSDT", side="LONG", quantity=1.0, entry_price=100.0, entry_time=t0, stop_price=96.0)
    runner, pm, _ = _make_runner(pos, trigger_r=0.75, buffer_bps=25.0)

    runner.process_candles(
        symbol="BTCUSDT",
        candles=[_candle(t0 + timedelta(minutes=5), 101.0, 103.5, 100.5, 103.0)],
        strategy=_FlatStrategy(),
        timestamp=t0 + timedelta(minutes=5),
    )

    assert pos.stop_price == pytest.approx(100.25)
    assert len(pm.stop_updates) == 1


def test_short_breakeven_triggers_with_fee_buffer() -> None:
    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    # entry=100, stop=104 -> initial_risk=4. trigger_r=0.75 -> trigger=97.0
    pos = Position(symbol="BTCUSDT", side="SHORT", quantity=1.0, entry_price=100.0, entry_time=t0, stop_price=104.0)
    runner, pm, _ = _make_runner(pos, trigger_r=0.75, buffer_bps=25.0)

    runner.process_candles(
        symbol="BTCUSDT",
        candles=[_candle(t0 + timedelta(minutes=5), 99.0, 99.5, 96.5, 97.0)],
        strategy=_FlatStrategy(),
        timestamp=t0 + timedelta(minutes=5),
    )

    assert pos.stop_price == pytest.approx(99.75)
    assert len(pm.stop_updates) == 1


def test_monotonic_ratchet_never_widens_or_repeats() -> None:
    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    # Stop is already above entry (101.0 > 100.25)
    pos = Position(symbol="BTCUSDT", side="LONG", quantity=1.0, entry_price=100.0, entry_time=t0, stop_price=101.0)
    runner, pm, _ = _make_runner(pos, trigger_r=0.75, buffer_bps=25.0)

    changed = runner._maybe_apply_breakeven_stop(position=pos, latest_close=110.0)

    assert changed is False
    assert pos.stop_price == 101.0
    assert pm.stop_updates == []


def test_stop_loss_priority_prevents_intrabar_lookahead() -> None:
    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    pos = Position(symbol="BTCUSDT", side="LONG", quantity=1.0, entry_price=100.0, entry_time=t0, stop_price=96.0)
    runner, pm, closes = _make_runner(pos, trigger_r=0.75, buffer_bps=25.0)

    # Candle hits stop (low=95.5 <= 96.0) AND closes above trigger (104.0) -> must stop out first
    res = runner.process_candles(
        symbol="BTCUSDT",
        candles=[_candle(t0 + timedelta(minutes=5), 99.0, 104.5, 95.5, 104.0)],
        strategy=_FlatStrategy(),
        timestamp=t0 + timedelta(minutes=5),
    )

    assert res.action == "CLOSE"
    assert len(closes) == 1 and closes[0]["exit_reason"] == "stop loss"
    assert pm.stop_updates == []


def test_settings_parsers_and_invalid_parameters() -> None:
    from app.config.settings import (
        DEFAULT_BREAKEVEN_BUFFER_BPS,
        DEFAULT_BREAKEVEN_TRIGGER_R,
        parse_breakeven_buffer_bps,
        parse_breakeven_trigger_r,
    )

    assert DEFAULT_BREAKEVEN_TRIGGER_R == 0.0
    assert DEFAULT_BREAKEVEN_BUFFER_BPS == 0.0
    assert parse_breakeven_trigger_r("0.75") == 0.75
    assert parse_breakeven_buffer_bps("25") == 25.0

    with pytest.raises(ValueError):
        parse_breakeven_trigger_r("-0.1")
    with pytest.raises(ValueError):
        parse_breakeven_buffer_bps("-1")
    with pytest.raises(ValueError):
        PaperTradingRunner(
            execution_engine=SimpleNamespace(position_manager=_FakePositionManager()),
            stop_policy=_FakeStopPolicy(),
            breakeven_trigger_r=float("nan"),
        )
