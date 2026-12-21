from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.trading.models import Position
from app.trading.runner import PaperTradingRunner, RunnerResult


class _FakePositionManager:
    def __init__(self, position: Position | None = None) -> None:
        self._positions: dict[str, Position] = {}
        if position is not None:
            self._positions[position.symbol] = position

    def has_position(self, symbol: str) -> bool:
        return symbol in self._positions

    def get_position(self, symbol: str) -> Position | None:
        return self._positions.get(symbol)


class _FakeStopPolicy:
    def calculate(self, *, side: str, entry_price: float, atr: float) -> float:
        return entry_price - atr if side == "LONG" else entry_price + atr

    def is_triggered(self, *, side: str, stop_price: float, high: float, low: float) -> bool:
        if side == "LONG":
            return low <= stop_price
        return high >= stop_price


class _FakeStrategy:
    def __init__(self, side: str, price: float, atr: float = 10.0) -> None:
        self._signal = SimpleNamespace(side=side, price=price, atr=atr)

    def generate_signal(self, *, symbol: str, candles) -> SimpleNamespace:
        return self._signal


def _make_candle(
    *,
    ts: datetime,
    open_: float,
    high: float,
    low: float,
    close: float,
) -> SimpleNamespace:
    return SimpleNamespace(
        timestamp=ts,
        open=open_,
        high=high,
        low=low,
        close=close,
    )


def _make_runner(
    *,
    position: Position | None,
    reversal_cooldown_seconds: float = 0.0,
    reversal_min_move_bps: float = 0.0,
) -> tuple[PaperTradingRunner, list[dict], list[dict]]:
    pm = _FakePositionManager(position)
    engine = SimpleNamespace(position_manager=pm)
    runner = PaperTradingRunner(
        execution_engine=engine,
        stop_policy=_FakeStopPolicy(),
        defer_execution=False,
        reversal_cooldown_seconds=reversal_cooldown_seconds,
        reversal_min_move_bps=reversal_min_move_bps,
    )

    close_calls: list[dict] = []
    open_calls: list[dict] = []

    def fake_close(*, symbol: str, exit_price: float, timestamp: datetime, exit_reason: str):
        close_calls.append(
            {
                "symbol": symbol,
                "exit_price": exit_price,
                "timestamp": timestamp,
                "exit_reason": exit_reason,
            }
        )
        pm._positions.pop(symbol, None)
        return RunnerResult(
            action="CLOSE",
            execution=SimpleNamespace(result=SimpleNamespace(success=True)),
            reason=exit_reason,
        )

    def fake_open(*, symbol: str, side: str, entry_price: float, stop_price: float, timestamp: datetime):
        open_calls.append(
            {
                "symbol": symbol,
                "side": side,
                "entry_price": entry_price,
                "stop_price": stop_price,
                "timestamp": timestamp,
            }
        )
        return RunnerResult(
            action="OPEN",
            execution=SimpleNamespace(result=SimpleNamespace(success=True)),
            reason="opened",
        )

    runner.close = fake_close  # type: ignore[method-assign]
    runner.open = fake_open  # type: ignore[method-assign]
    return runner, close_calls, open_calls


def _base_position(entry_time: datetime, entry_price: float = 100.0, stop_price: float = 95.0) -> Position:
    return Position(
        symbol="BTCUSDT",
        side="LONG",
        quantity=1.0,
        entry_price=entry_price,
        entry_time=entry_time,
        stop_price=stop_price,
    )


def test_zero_config_preserves_legacy_reversal() -> None:
    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=60)
    runner, closes, opens = _make_runner(position=_base_position(t0))

    res = runner.process_candles(
        symbol="BTCUSDT",
        candles=[_make_candle(ts=t1, open_=100.0, high=100.5, low=99.5, close=100.05)],
        strategy=_FakeStrategy(side="SHORT", price=100.05),
        timestamp=t1,
    )

    assert res.action == "OPEN"
    assert len(closes) == 1 and closes[0]["exit_reason"] == "strategy reversal"
    assert len(opens) == 1 and opens[0]["side"] == "SHORT"


def test_cooldown_blocks_early_reversal_without_side_effects() -> None:
    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=1799)
    runner, closes, opens = _make_runner(
        position=_base_position(t0),
        reversal_cooldown_seconds=1800.0,
    )

    res = runner.process_candles(
        symbol="BTCUSDT",
        candles=[_make_candle(ts=t1, open_=100.0, high=101.0, low=99.0, close=101.0)],
        strategy=_FakeStrategy(side="SHORT", price=101.0),
        timestamp=t1,
    )

    assert res.action == "HOLD"
    assert res.execution is None
    assert "cooldown" in res.reason
    assert closes == []
    assert opens == []


def test_cooldown_allows_reversal_at_boundary() -> None:
    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=1800)
    runner, closes, opens = _make_runner(
        position=_base_position(t0),
        reversal_cooldown_seconds=1800.0,
    )

    res = runner.process_candles(
        symbol="BTCUSDT",
        candles=[_make_candle(ts=t1, open_=100.0, high=101.0, low=99.0, close=101.0)],
        strategy=_FakeStrategy(side="SHORT", price=101.0),
        timestamp=t1,
    )

    assert res.action == "OPEN"
    assert len(closes) == 1 and closes[0]["exit_reason"] == "strategy reversal"
    assert len(opens) == 1


def test_min_move_bps_blocks_flat_chop_and_allows_sufficient_move() -> None:
    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=10)

    runner_block, closes_b, opens_b = _make_runner(
        position=_base_position(t0, entry_price=100.0),
        reversal_min_move_bps=35.0,
    )
    res_block = runner_block.process_candles(
        symbol="BTCUSDT",
        candles=[_make_candle(ts=t1, open_=100.0, high=100.2, low=99.8, close=100.15)],
        strategy=_FakeStrategy(side="SHORT", price=100.15),
        timestamp=t1,
    )
    assert res_block.action == "HOLD"
    assert "min move" in res_block.reason
    assert closes_b == [] and opens_b == []

    runner_allow, closes_a, opens_a = _make_runner(
        position=_base_position(t0, entry_price=100.0),
        reversal_min_move_bps=35.0,
    )
    res_allow = runner_allow.process_candles(
        symbol="BTCUSDT",
        candles=[_make_candle(ts=t1, open_=100.0, high=100.5, low=99.8, close=100.40)],
        strategy=_FakeStrategy(side="SHORT", price=100.40),
        timestamp=t1,
    )
    assert res_allow.action == "OPEN"
    assert len(closes_a) == 1 and len(opens_a) == 1


def test_stop_loss_bypasses_reversal_gate() -> None:
    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=30)
    runner, closes, opens = _make_runner(
        position=_base_position(t0, entry_price=100.0, stop_price=95.0),
        reversal_cooldown_seconds=3600.0,
        reversal_min_move_bps=500.0,
    )

    res = runner.process_candles(
        symbol="BTCUSDT",
        candles=[_make_candle(ts=t1, open_=99.0, high=99.5, low=94.5, close=96.0)],
        strategy=_FakeStrategy(side="SHORT", price=96.0),
        timestamp=t1,
    )

    assert res.action == "CLOSE"
    assert len(closes) == 1 and closes[0]["exit_reason"] == "stop loss"
    assert opens == []


def test_explicit_close_bypasses_reversal_gate() -> None:
    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=30)
    runner, closes, opens = _make_runner(
        position=_base_position(t0, entry_price=100.0, stop_price=95.0),
        reversal_cooldown_seconds=3600.0,
        reversal_min_move_bps=500.0,
    )

    res = runner.process_candles(
        symbol="BTCUSDT",
        candles=[_make_candle(ts=t1, open_=100.0, high=100.2, low=99.8, close=100.05)],
        strategy=_FakeStrategy(side="CLOSE", price=100.05),
        timestamp=t1,
    )

    assert res.action == "CLOSE"
    assert len(closes) == 1 and closes[0]["exit_reason"] == "strategy exit"
    assert opens == []


@pytest.mark.parametrize(
    ("cooldown", "min_move"),
    [
        (-1.0, 0.0),
        (0.0, -5.0),
        (float("nan"), 0.0),
        (0.0, float("inf")),
        (True, 0.0),
    ],
)
def test_invalid_gate_parameters_raise_value_error(cooldown, min_move) -> None:
    with pytest.raises(ValueError):
        PaperTradingRunner(
            execution_engine=SimpleNamespace(position_manager=_FakePositionManager()),
            stop_policy=_FakeStopPolicy(),
            reversal_cooldown_seconds=cooldown,
            reversal_min_move_bps=min_move,
        )


def test_settings_parsers_for_reversal_gate() -> None:
    from app.config.settings import (
        DEFAULT_REVERSAL_COOLDOWN_SECONDS,
        DEFAULT_REVERSAL_MIN_MOVE_BPS,
        parse_reversal_cooldown_seconds,
        parse_reversal_min_move_bps,
    )

    assert DEFAULT_REVERSAL_COOLDOWN_SECONDS == 0.0
    assert DEFAULT_REVERSAL_MIN_MOVE_BPS == 0.0
    assert parse_reversal_cooldown_seconds("1800") == 1800.0
    assert parse_reversal_min_move_bps("35.5") == 35.5
    with pytest.raises(ValueError):
        parse_reversal_cooldown_seconds("-1")
    with pytest.raises(ValueError):
        parse_reversal_min_move_bps("-0.1")


def test_deferred_execute_intent_blocks_reversal_and_cancels_intent() -> None:
    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=600)
    runner, closes, opens = _make_runner(
        position=_base_position(t0, entry_price=100.0, stop_price=95.0),
        reversal_cooldown_seconds=1800.0,
        reversal_min_move_bps=35.0,
    )

    finished: list[tuple[str, str, str]] = []
    runner._finish_intent = lambda intent_id, status, reason: finished.append((intent_id, status, reason))  # type: ignore[method-assign]

    intent = SimpleNamespace(
        intent_id="intent-rev-1",
        symbol="BTCUSDT",
        side="SHORT",
        atr=2.0,
    )
    latest = _make_candle(ts=t1, open_=100.10, high=100.20, low=99.90, close=100.10)

    res = runner._execute_intent(
        intent=intent,
        latest=latest,
    )

    assert res.action == "INTENT_CANCELLED"
    assert res.execution is None
    assert "cooldown" in res.reason
    assert closes == []
    assert opens == []
    assert finished == [("intent-rev-1", "CANCELLED", res.reason)]
