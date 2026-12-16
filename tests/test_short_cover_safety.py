"""
Phase 3 P4: Short-cover stop-loss safety & short collateral reservation.

A SHORT has unbounded loss. Covering it (stop-loss, reversal close,
manual close, partial or full) is a REQUIRED risk reduction and must
never be trapped by the broker cash check: the BUY that buys back the
shorted quantity bypasses "insufficient paper cash" and may drive cash
negative by the exact true loss (which then fails closed on restart for
human review). A BUY that would FLIP a SHORT into a LONG is not a cover
and keeps the cash check.

Symmetrically, a new LONG can never spend cash an open SHORT may need:
PaperBroker.spendable_cash() reserves abs(qty) * mark * (1 + fee) per
open SHORT and open_position() passes that as cash_available to the risk
manager. With no SHORTs this is exactly broker cash (P1/P2/P3 parity).
"""

from datetime import timedelta

import pytest

from app.database.models import load_broker_orders
from app.risk.manager import RiskManager
from app.risk.models import RiskConfig
from app.strategy.stop_policy import StopPolicy
from app.trading.broker import PaperBroker
from app.trading.execution import ExecutionEngine
from app.trading.journal import (
    initialize_trade_journal,
    load_all_trades,
)
from app.trading.models import OrderRequest, Position
from app.trading.position_manager import PositionManager
from app.trading.price_provider import MarkQuote, PortfolioEquityError
from app.trading.runner import PaperTradingRunner

from tests.test_broker_order_ledger import TS


NOW = TS


class StaticQuotes:
    """Minimal mark provider keyed by symbol with fixed quotes."""

    def __init__(self, quotes):
        self.quotes = quotes
        self.timeframe = "1m"

    def get_mark_quote(self, symbol, *, evaluation_time):
        price = self.quotes.get(symbol)
        if price is None:
            return None
        return MarkQuote(price=price, timestamp=NOW)


def make_engine(
    cash=10_000.0,
    quotes=None,
    fee_rate=0.0,
    risk_equity=None,
):
    return ExecutionEngine(
        broker=PaperBroker(initial_cash=cash, fee_rate=fee_rate),
        risk_manager=RiskManager(
            initial_equity=risk_equity if risk_equity is not None else cash,
            config=RiskConfig(
                risk_per_trade=0.01,
                maximum_position_pct=1.0,
                minimum_position_size=0.0,
                max_concurrent_positions=3,
                daily_loss_limit_pct=0.05,
                max_drawdown_pct=1.0,
            ),
        ),
        position_manager=PositionManager(),
        mark_price_provider=StaticQuotes(quotes or {}),
    )


def make_runner(engine):
    return PaperTradingRunner(
        execution_engine=engine,
        stop_policy=StopPolicy(atr_multiplier=1.5),
        defer_execution=False,
    )


def seed_short(engine, symbol="BTCUSDT", quantity=100.0, entry_price=100.0):
    """Seed a SHORT with real sale proceeds so the cash book balances."""
    sell = engine.broker.execute(
        _order(symbol, "SELL", quantity, entry_price),
    )
    assert sell.success

    engine.position_manager.restore_position(
        Position(
            symbol=symbol,
            side="SHORT",
            quantity=quantity,
            entry_price=entry_price,
            entry_time=NOW,
            stop_price=entry_price + 5.0,
            trade_id=f"seed-{symbol}",
        )
    )
    engine.risk_manager.restore_open_positions(
        engine.position_manager.position_count()
    )


# ---------------------------------------------------------------------------
# Gap-up loss exceeding cash: cover must never be trapped open
# ---------------------------------------------------------------------------


def test_broker_cover_buy_beyond_cash_succeeds_and_records_true_loss():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.0)

    # Sell 100 @ 100 -> cash 20_000, position -100.
    sell = broker.execute(
        _order("BTCUSDT", "SELL", 100.0, 100.0),
    )
    assert sell.success
    assert broker.cash == pytest.approx(20_000.0)
    assert broker.positions["BTCUSDT"] == pytest.approx(-100.0)

    # Gap-up beyond the credit: 20_000 - 100*250 = -5_000, the exact
    # true loss beyond the proceeds; never trapped open.
    cover = broker.execute(
        _order("BTCUSDT", "BUY", 100.0, 250.0),
    )

    assert cover.success is True
    assert cover.reason == "paper order executed"
    assert broker.cash == pytest.approx(-5_000.0)
    assert broker.positions["BTCUSDT"] == pytest.approx(0.0)


def _order(symbol, side, quantity, price, order_id=None):
    return OrderRequest(
        symbol=symbol,
        side=side,
        quantity=quantity,
        price=price,
        timestamp=NOW,
        order_id=order_id,
    )


def test_engine_close_of_losing_short_succeeds_with_negative_cash():
    initialize_trade_journal()
    engine = make_engine(cash=10_000.0, quotes={"BTCUSDT": 250.0}, fee_rate=0.0)
    seed_short(engine, quantity=100.0, entry_price=100.0)

    closed = engine.close_position(
        symbol="BTCUSDT",
        exit_price=250.0,
        timestamp=NOW + timedelta(minutes=1),
        exit_reason="manual",
        order_id="seed-BTCUSDT:close",
    )

    assert closed.result.success is True
    assert engine.broker.cash == pytest.approx(-5_000.0)
    assert engine.position_manager.get_position("BTCUSDT") is None

    # Exact true loss journaled: pnl = (entry - exit) * qty =
    # (100 - 250) * 100 = -15_000, minus fees (fee_rate=0).
    rows = load_all_trades()
    assert len(rows) == 1
    assert rows[0]["pnl"] == pytest.approx(-15_000.0)


def test_stop_loss_on_losing_short_closes_via_runner():
    initialize_trade_journal()
    engine = make_engine(cash=10_000.0, quotes={"BTCUSDT": 130.0}, fee_rate=0.0)
    runner = make_runner(engine)
    seed_short(engine, quantity=100.0, entry_price=100.0)

    bars = [
        {
            "open": 129.0,
            "high": 131.0,
            "low": 128.0,
            "close": 130.0,
            "timeframe": "1m",
            "timestamp": NOW + timedelta(minutes=1),
        },
    ]

    result = runner.process_candles(
        symbol="BTCUSDT",
        candles=bars,
        strategy=_flat_strategy(),
        timestamp=NOW + timedelta(minutes=1),
    )

    assert result.execution is not None
    assert result.execution.result.success is True
    assert result.execution.result.reason == "paper order executed"
    assert engine.position_manager.get_position("BTCUSDT") is None
    assert engine.broker.positions.get("BTCUSDT", 0.0) == pytest.approx(0.0)


class _FlatStrategy:
    def generate_signal(self, *, symbol, candles):
        return type(
            "Signal",
            (),
            {"side": "FLAT", "atr": None, "price": candles[-1].close},
        )()


def _flat_strategy():
    return _FlatStrategy()


def test_insolvent_negative_cash_fails_closed_on_restart():
    initialize_trade_journal()
    engine = make_engine(cash=10_000.0, quotes={"BTCUSDT": 250.0}, fee_rate=0.0)
    seed_short(engine, quantity=100.0, entry_price=100.0)

    closed = engine.close_position(
        symbol="BTCUSDT",
        exit_price=250.0,
        timestamp=NOW + timedelta(minutes=1),
        exit_reason="manual",
        order_id="insolvent:close",
    )
    assert closed.result.success is True
    assert engine.broker.cash == pytest.approx(-5_000.0)

    engine.broker.save_state()

    restarted = PaperBroker(initial_cash=10_000.0, fee_rate=0.0)
    with pytest.raises(ValueError):
        restarted.load_state()


def test_insolvent_negative_cash_rejects_new_entries():
    initialize_trade_journal()
    engine = make_engine(cash=10_000.0, quotes={"BTCUSDT": 250.0}, fee_rate=0.0)
    seed_short(engine, quantity=100.0, entry_price=100.0)

    closed = engine.close_position(
        symbol="BTCUSDT",
        exit_price=250.0,
        timestamp=NOW + timedelta(minutes=1),
        exit_reason="manual",
        order_id="insolvent2:close",
    )
    assert closed.result.success is True
    assert engine.broker.cash == pytest.approx(-5_000.0)

    # Any subsequent entry fails closed: portfolio equity with the
    # realized loss booked is negative, so valuation raises before
    # sizing ever runs.
    with pytest.raises(PortfolioEquityError):
        engine.open_position(
            symbol="ETHUSDT",
            side="LONG",
            entry_price=100.0,
            stop_price=95.0,
            timestamp=NOW + timedelta(minutes=2),
        )

    assert engine.position_manager.get_position("ETHUSDT") is None


# ---------------------------------------------------------------------------
# Partial cover beyond cash succeeds; flipping BUY is NOT exempted
# ---------------------------------------------------------------------------


def test_partial_short_cover_beyond_cash_succeeds():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.0)
    broker.positions["BTCUSDT"] = -100.0

    # Cash 10_000 but covering 60 units @ 300 costs 18_000 > cash.
    cover = broker.execute(_order("BTCUSDT", "BUY", 60.0, 300.0))

    assert cover.success is True
    assert broker.positions["BTCUSDT"] == pytest.approx(-40.0)
    assert broker.cash == pytest.approx(-8_000.0)


def test_buy_that_would_flip_short_to_long_is_not_exempted():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.0)
    broker.positions["BTCUSDT"] = -100.0

    # BUY 150 would flip -100 to +50: NOT a cover, cash check applies.
    # Cost 150 * 300 = 45_000 > 10_000 cash.
    flipped = broker.execute(_order("BTCUSDT", "BUY", 150.0, 300.0))

    assert flipped.success is False
    assert flipped.reason == "insufficient paper cash"
    assert broker.positions["BTCUSDT"] == pytest.approx(-100.0)
    assert broker.cash == pytest.approx(10_000.0)
    assert load_broker_orders() == []


# ---------------------------------------------------------------------------
# Multi-symbol collateral reservation
# ---------------------------------------------------------------------------


def test_new_long_cannot_spend_reserved_short_cover_cash():
    engine = make_engine(cash=10_000.0, quotes={"BTCUSDT": 100.0}, fee_rate=0.0)
    seed_short(engine, symbol="BTCUSDT", quantity=50.0, entry_price=100.0)

    # Seeded via a real SELL: cash = 10_000 + 5_000 = 15_000.
    # Reserve = 50 * 100 = 5_000 -> spendable 10_000.
    assert engine.broker.spendable_cash(mark_prices={"BTCUSDT": 100.0}) == (
        pytest.approx(10_000.0)
    )

    result = engine.open_position(
        symbol="ETHUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=NOW,
    )

    # Sizing is capped by spendable 10_000 (not raw cash 15_000), so the
    # BTC cover reserve of 5_000 stays untouched.
    assert result.result.success is True
    assert engine.broker.cash >= 5_000.0 - 1e-6
    eth_cost = 15_000.0 - engine.broker.cash
    assert eth_cost <= 10_000.0 + 1e-6

    closed = engine.close_position(
        symbol="BTCUSDT",
        exit_price=100.0,
        timestamp=NOW + timedelta(minutes=1),
        exit_reason="manual",
        order_id="seed-BTCUSDT:close",
    )
    # Closing BTC at mark restores the reserved 5_000 cover cash.
    assert closed.result.success is True
    assert engine.broker.cash >= 0.0


def test_closing_short_then_long_full_cash_available_again():
    engine = make_engine(cash=10_000.0, quotes={"BTCUSDT": 100.0}, fee_rate=0.0)
    seed_short(engine, symbol="BTCUSDT", quantity=50.0, entry_price=100.0)

    closed = engine.close_position(
        symbol="BTCUSDT",
        exit_price=100.0,
        timestamp=NOW + timedelta(minutes=1),
        exit_reason="manual",
        order_id="seed-BTCUSDT:close",
    )
    assert closed.result.success is True

    # No SHORT left: parity with P1/P2/P3.
    assert engine.broker.spendable_cash(mark_prices={}) == pytest.approx(
        engine.broker.cash
    )


# ---------------------------------------------------------------------------
# spendable_cash shrinks dynamically as the SHORT mark rises
# ---------------------------------------------------------------------------


def test_losing_short_shrinks_spendable_cash_and_floors_at_zero():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.0)
    broker.positions["BTCUSDT"] = -100.0

    # mark 50 -> reserve 5_000 -> spendable 5_000.
    assert broker.spendable_cash(mark_prices={"BTCUSDT": 50.0}) == (
        pytest.approx(5_000.0)
    )

    # mark 120 -> reserve 12_000 -> spendable floors at 0.
    assert broker.spendable_cash(mark_prices={"BTCUSDT": 120.0}) == 0.0

    # mark 99 -> reserve 9_900 -> spendable 100.
    assert broker.spendable_cash(mark_prices={"BTCUSDT": 99.0}) == (
        pytest.approx(100.0)
    )


def test_floored_spendable_cash_limits_new_long_sizing():
    # Seeded via a real SELL: cash = 10_000 + 50*100 = 15_000, equity at
    # mark 120 = 15_000 - 6_000 = 9_000. Cover reserve = 6_000 ->
    # spendable 9_000: the LONG is sized by spendable cash so the BTC
    # cover stays intact.
    engine = make_engine(cash=10_000.0, quotes={"BTCUSDT": 120.0}, fee_rate=0.0)
    seed_short(engine, symbol="BTCUSDT", quantity=50.0, entry_price=100.0)

    assert engine.broker.spendable_cash(mark_prices={"BTCUSDT": 120.0}) == (
        pytest.approx(9_000.0)
    )

    result = engine.open_position(
        symbol="ETHUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=NOW,
    )

    assert result.result.success is True
    # LONG sized by spendable 9_000: cash 15_000 - cost <= 6_000 stays
    # as the BTC cover reserve.
    assert engine.broker.cash >= 6_000.0 - 1e-6

    # Closing the SHORT at mark 120: the cover BUY removes the reserved
    # obligation; cash after stays at the post-entry level minus the
    # mark-up loss on the short (30 * (120-100) = 600).
    closed = engine.close_position(
        symbol="BTCUSDT",
        exit_price=120.0,
        timestamp=NOW + timedelta(minutes=1),
        exit_reason="manual",
        order_id="seed-BTCUSDT:close",
    )
    assert closed.result.success is True
    assert engine.broker.cash == pytest.approx(7_200.0)


def test_floored_spendable_cash_caps_new_long_sizing():
    # With seeded sale proceeds, reserve > cash requires the SHORT to be
    # losing: qty 40@100 (cash = 1_000 + 4_000 = 5_000 proceeds credit)
    # marked at 130 -> reserve 5_200 > cash... equity then <= 0 and the
    # entry fails at valuation. The realistic floor scenario: the LONG
    # is sized by spendable cash, not raw cash, so it can never eat the
    # reserve. Demonstrate the sizing cap directly.
    engine = make_engine(cash=1_000.0, quotes={"BTCUSDT": 105.0}, fee_rate=0.0)
    seed_short(engine, symbol="BTCUSDT", quantity=30.0, entry_price=100.0)

    # Cash = 1_000 + 3_000 = 4_000. Reserve = 30*105 = 3_150 ->
    # spendable = 850 < raw cash 4_000.
    assert engine.broker.spendable_cash(
        mark_prices={"BTCUSDT": 105.0}
    ) == pytest.approx(850.0)

    result = engine.open_position(
        symbol="ETHUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=NOW,
    )

    assert result.result.success is True
    # ETH cost <= spendable 850: the BTC cover reserve (3_150) intact.
    assert engine.broker.cash >= 3_150.0 - 1e-6
    assert engine.broker.cash <= 4_000.0 + 1e-6


# ---------------------------------------------------------------------------
# spendable_cash fail-closed validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mark_prices",
    [
        {},  # missing quote for the open SHORT
        {"BTCUSDT": 0.0},
        {"BTCUSDT": -1.0},
        {"BTCUSDT": float("nan")},
        {"BTCUSDT": float("inf")},
    ],
)
def test_spendable_cash_fail_closed_on_missing_or_invalid_mark(mark_prices):
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.0)
    broker.positions["BTCUSDT"] = -50.0

    with pytest.raises(PortfolioEquityError):
        broker.spendable_cash(mark_prices=mark_prices)


def test_spendable_cash_rejects_non_finite_cash():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.0)
    broker.cash = float("nan")

    with pytest.raises(PortfolioEquityError):
        broker.spendable_cash(mark_prices={})


def test_spendable_cash_with_no_shorts_is_exact_cash_parity():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    broker.positions["ETHUSDT"] = 2.0  # LONG only

    assert broker.spendable_cash(mark_prices={}) == pytest.approx(10_000.0)


def test_spendable_cash_ignores_flat_entries():
    broker = PaperBroker(initial_cash=7_500.0, fee_rate=0.001)
    broker.positions["ETHUSDT"] = 0.0

    assert broker.spendable_cash(mark_prices={}) == pytest.approx(7_500.0)


# ---------------------------------------------------------------------------
# LONG-only parity: fee-aware sizing unchanged when no SHORT is open
# ---------------------------------------------------------------------------


def test_long_only_fee_aware_sizing_unchanged():
    engine = make_engine(cash=10_000.0, quotes={}, fee_rate=0.001)

    result = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=90.0,
        timestamp=NOW,
    )

    assert result.result.success is True
    # cash_available == broker.cash == 10_000 exactly as before P4, so
    # sizing is unchanged: raw_quantity = equity*1% / stop_distance(10)
    # = 10.0 shares, same as the legacy path.
    assert result.result.quantity == pytest.approx(100.0 / (100.0 * 1.001 - 90.0 * 0.999))


def test_short_side_evaluation_unchanged():
    engine = make_engine(cash=10_000.0, quotes={}, fee_rate=0.0)

    result = engine.open_position(
        symbol="BTCUSDT",
        side="SHORT",
        entry_price=100.0,
        stop_price=105.0,
        timestamp=NOW,
    )

    assert result.result.success is True
    assert engine.broker.positions["BTCUSDT"] < 0.0


# ---------------------------------------------------------------------------
# Restart with a SHORT: negative cash still fails closed
# ---------------------------------------------------------------------------


def test_persisted_short_state_reloads_and_reserves():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    broker.positions["BTCUSDT"] = -50.0
    broker.save_state()

    restarted = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    assert restarted.load_state() is True
    assert restarted.positions["BTCUSDT"] == pytest.approx(-50.0)

    # Reserve at mark 100: 50*100*1.001 = 5_005 -> spendable 4_995.
    assert restarted.spendable_cash(mark_prices={"BTCUSDT": 100.0}) == (
        pytest.approx(10_000.0 - 50.0 * 100.0 * 1.001)
    )
