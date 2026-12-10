from copy import deepcopy
from datetime import datetime, timedelta, timezone
import math

import pytest

from app.database.models import (
    load_broker_orders,
    save_candle,
    save_position,
)
from app.market.models import Candle
from app.risk.manager import RiskManager
from app.risk.models import RiskConfig
from app.trading.bootstrap import create_paper_trading_engine
from app.trading.broker import PaperBroker
from app.trading.execution import ExecutionEngine, verify_holdings_consistency
from app.trading.intent_manager import load_pending_intents
from app.trading.journal import initialize_trade_journal
from app.trading.models import Position
from app.trading.position_manager import PositionManager
from app.trading.price_provider import (
    DatabaseMarkPriceProvider,
    MarkQuote,
    PortfolioEquityError,
    timeframe_delta,
)
from app.trading.reconciliation import reconcile_trading_state
from app.trading.runner import PaperTradingRunner
from app.strategy.stop_policy import StopPolicy


NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


class StaticMarkPriceProvider:
    def __init__(self, quotes: dict[str, MarkQuote | None]) -> None:
        self.quotes = quotes
        self.requested: list[str] = []
        self.evaluation_times: list[datetime] = []

    def get_mark_quote(
        self, symbol: str, *, evaluation_time: datetime
    ) -> MarkQuote | None:
        self.requested.append(symbol)
        self.evaluation_times.append(evaluation_time)
        return self.quotes.get(symbol)


def make_engine(
    *,
    provider: StaticMarkPriceProvider | None = None,
    max_mark_age: timedelta | None = timedelta(minutes=1),
    initial_cash: float = 10_000.0,
) -> ExecutionEngine:
    return ExecutionEngine(
        broker=PaperBroker(initial_cash=initial_cash, fee_rate=0.0),
        risk_manager=RiskManager(
            initial_equity=initial_cash,
            config=RiskConfig(
                risk_per_trade=0.01,
                maximum_position_pct=1.0,
                minimum_position_size=0.0,
                max_concurrent_positions=3,
                daily_loss_limit_pct=0.05,
                max_drawdown_pct=0.10,
            ),
        ),
        position_manager=PositionManager(),
        mark_price_provider=provider,
        max_mark_age=max_mark_age,
    )


def seed_long_position(
    engine: ExecutionEngine,
    *,
    symbol: str = "BTCUSDT",
    quantity: float = 50.0,
    entry_price: float = 100.0,
) -> None:
    engine.broker.cash -= quantity * entry_price
    engine.broker.positions[symbol] = quantity
    engine.position_manager.restore_position(
        Position(
            symbol=symbol,
            side="LONG",
            quantity=quantity,
            entry_price=entry_price,
            entry_time=NOW,
            trade_id=f"seed-{symbol}",
        )
    )
    engine.risk_manager.restore_open_positions(
        engine.position_manager.position_count()
    )


def open_long(
    engine: ExecutionEngine,
    *,
    symbol: str,
    price: float = 100.0,
    timestamp: datetime = NOW,
):
    return engine.open_position(
        symbol=symbol,
        side="LONG",
        entry_price=price,
        stop_price=price - 2.0,
        timestamp=timestamp,
    )


def assert_fail_closed(engine: ExecutionEngine, *, message: str | None = None):
    state_before = deepcopy(engine.risk_manager.state)
    positions_before = engine.position_manager.all_positions()
    orders_before = load_broker_orders()

    with pytest.raises(PortfolioEquityError, match=message):
        open_long(engine, symbol="ETHUSDT")

    assert load_broker_orders() == orders_before
    assert engine.position_manager.all_positions() == positions_before
    assert engine.risk_manager.state == state_before


def test_portfolio_equity_flat_is_cash():
    broker = PaperBroker(initial_cash=1_000.0)

    assert broker.portfolio_equity(mark_prices={}) == 1_000.0


def test_portfolio_equity_marks_long_and_short_positions_once():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=2.0,
        price=100.0,
        timestamp=NOW,
    )
    broker.execute_market_order(
        symbol="ETHUSDT",
        side="SELL",
        quantity=3.0,
        price=50.0,
        timestamp=NOW,
    )

    # Cash already includes entry fees; open exposure contributes only its
    # signed marked value, not entry notional or PnL a second time.
    assert broker.portfolio_equity(
        mark_prices={"BTCUSDT": 110.0, "ETHUSDT": 40.0}
    ) == pytest.approx(10_049.65)


def test_portfolio_equity_ignores_flat_in_memory_positions():
    broker = PaperBroker(initial_cash=1_000.0)
    broker.positions["BTCUSDT"] = 0.0

    assert broker.portfolio_equity(mark_prices={}) == 1_000.0


@pytest.mark.parametrize(
    "mark_prices",
    [
        {},
        {"BTCUSDT": 0.0},
        {"BTCUSDT": -1.0},
        {"BTCUSDT": math.nan},
        {"BTCUSDT": math.inf},
        {"BTCUSDT": -math.inf},
    ],
)
def test_portfolio_equity_rejects_missing_or_invalid_marks(mark_prices):
    broker = PaperBroker(initial_cash=1_000.0)
    broker.positions["BTCUSDT"] = 1.0

    with pytest.raises(PortfolioEquityError):
        broker.portfolio_equity(mark_prices=mark_prices)


def test_second_symbol_long_uses_portfolio_equity_without_false_drawdown():
    provider = StaticMarkPriceProvider(
        {"BTCUSDT": MarkQuote(price=100.0, timestamp=NOW)}
    )
    engine = make_engine(provider=provider)

    first = open_long(engine, symbol="BTCUSDT")
    second = open_long(engine, symbol="ETHUSDT")

    assert first.result.success
    assert second.result.success
    assert engine.risk_manager.state.halted is False
    assert engine.risk_manager.state.equity_peak == pytest.approx(10_000.0)
    assert provider.requested == ["BTCUSDT"]


def test_short_does_not_inflate_equity_peak_when_opening_second_symbol():
    provider = StaticMarkPriceProvider(
        {"BTCUSDT": MarkQuote(price=100.0, timestamp=NOW)}
    )
    engine = make_engine(provider=provider)

    short = engine.open_position(
        symbol="BTCUSDT",
        side="SHORT",
        entry_price=100.0,
        stop_price=102.0,
        timestamp=NOW,
    )
    second = open_long(engine, symbol="ETHUSDT")

    assert short.result.success
    assert second.result.success
    assert engine.risk_manager.state.equity_peak == pytest.approx(10_000.0)


def test_unrealized_portfolio_loss_triggers_drawdown_halt():
    provider = StaticMarkPriceProvider(
        {"BTCUSDT": MarkQuote(price=70.0, timestamp=NOW)}
    )
    engine = make_engine(provider=provider)
    assert open_long(engine, symbol="BTCUSDT").result.success

    result = open_long(engine, symbol="ETHUSDT")

    assert result.result.success is False
    assert result.result.reason == "drawdown limit exceeded"
    assert engine.risk_manager.state.halted is True
    assert engine.position_manager.get_position("ETHUSDT") is None


@pytest.mark.parametrize(
    "scenario",
    [
        "no_provider",
        "missing_quote",
        "stale_quote",
        "future_quote",
        "naive_quote_timestamp",
        "zero_price",
        "negative_price",
        "nan_price",
        "positive_infinity_price",
        "negative_infinity_price",
    ],
)
def test_invalid_other_position_mark_fails_closed_without_side_effects(scenario):
    provider = None
    max_mark_age = timedelta(minutes=1)
    if scenario != "no_provider":
        quote_timestamp = NOW
        quote_price = 100.0
        if scenario == "stale_quote":
            quote_timestamp = NOW - timedelta(minutes=2)
        elif scenario == "future_quote":
            quote_timestamp = NOW + timedelta(seconds=1)
        elif scenario == "naive_quote_timestamp":
            quote_timestamp = NOW.replace(tzinfo=None)
        elif scenario == "zero_price":
            quote_price = 0.0
        elif scenario == "negative_price":
            quote_price = -1.0
        elif scenario == "nan_price":
            quote_price = math.nan
        elif scenario == "positive_infinity_price":
            quote_price = math.inf
        elif scenario == "negative_infinity_price":
            quote_price = -math.inf

        provider = StaticMarkPriceProvider(
            {
                "BTCUSDT": (
                    None
                    if scenario == "missing_quote"
                    else MarkQuote(
                        price=quote_price,
                        timestamp=quote_timestamp,
                    )
                )
            }
        )

    engine = make_engine(provider=provider, max_mark_age=max_mark_age)
    seed_long_position(engine)

    assert_fail_closed(engine)
    assert load_broker_orders() == []
    assert engine.position_manager.get_position("ETHUSDT") is None


def test_broker_position_without_position_manager_record_fails_closed():
    engine = make_engine(
        provider=StaticMarkPriceProvider(
            {"BTCUSDT": MarkQuote(price=100.0, timestamp=NOW)}
        )
    )
    engine.broker.cash -= 5_000.0
    engine.broker.positions["BTCUSDT"] = 50.0

    assert_fail_closed(engine, message="holdings mismatch")
    assert load_broker_orders() == []


def test_close_position_is_unblocked_when_another_symbol_has_no_mark():
    provider = StaticMarkPriceProvider({})
    engine = make_engine(provider=provider)
    seed_long_position(engine)
    engine.broker.cash -= 5_000.0
    engine.broker.positions["ETHUSDT"] = 50.0
    engine.position_manager.restore_position(
        Position(
            symbol="ETHUSDT",
            side="LONG",
            quantity=50.0,
            entry_price=100.0,
            entry_time=NOW,
        )
    )
    engine.risk_manager.restore_open_positions(2)

    result = engine.close_position(
        symbol="BTCUSDT",
        exit_price=100.0,
        timestamp=NOW,
    )

    assert result.result.success
    assert engine.position_manager.get_position("BTCUSDT") is None
    assert provider.requested == []


def test_database_mark_provider_returns_latest_closed_candle_at_evaluation_time():
    older = NOW - timedelta(minutes=1)
    save_candle(
        Candle(
            symbol="BTCUSDT",
            timeframe="1m",
            open=100.0,
            high=102.0,
            low=99.0,
            close=101.0,
            volume=1.0,
            timestamp=older,
        )
    )
    save_candle(
        Candle(
            symbol="BTCUSDT",
            timeframe="1m",
            open=101.0,
            high=103.0,
            low=100.0,
            close=102.0,
            volume=2.0,
            timestamp=NOW,
        )
    )
    save_candle(
        Candle(
            symbol="BTCUSDT",
            timeframe="5m",
            open=102.0,
            high=104.0,
            low=101.0,
            close=103.0,
            volume=3.0,
            timestamp=NOW + timedelta(minutes=1),
        )
    )

    provider = DatabaseMarkPriceProvider()

    # At NOW the 12:00-open candle has not closed yet (it closes 12:01):
    # using its close would be look-ahead. The 11:59 candle closes
    # exactly at NOW, so it is eligible (close_time <= evaluation_time)
    # and the returned timestamp is that close time.
    assert provider.get_mark_quote(
        "BTCUSDT", evaluation_time=NOW
    ) == MarkQuote(101.0, NOW)

    # One microsecond before that close, no candle is eligible yet.
    assert (
        provider.get_mark_quote(
            "BTCUSDT", evaluation_time=NOW - timedelta(microseconds=1)
        )
        is None
    )

    # At the next minute boundary the 12:00 candle is the latest closed.
    assert provider.get_mark_quote(
        "BTCUSDT", evaluation_time=NOW + timedelta(minutes=1)
    ) == MarkQuote(102.0, NOW + timedelta(minutes=1))

    assert (
        provider.get_mark_quote(
            "UNKNOWN", evaluation_time=NOW + timedelta(minutes=1)
        )
        is None
    )

    with pytest.raises(PortfolioEquityError):
        provider.get_mark_quote(
            "BTCUSDT", evaluation_time=NOW.replace(tzinfo=None)
        )


def test_database_mark_provider_returns_none_when_candle_table_is_missing(
    monkeypatch,
):
    import sqlite3

    from app.trading import price_provider

    connection = sqlite3.connect(":memory:")
    monkeypatch.setattr(price_provider, "get_connection", lambda: connection)

    assert (
        DatabaseMarkPriceProvider().get_mark_quote(
            "BTCUSDT", evaluation_time=NOW
        )
        is None
    )
    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute("SELECT 1")


def test_database_mark_provider_selects_latest_by_parsed_time_not_string_order():
    # Stored rows use mixed representations. Lexicographic string order
    # would rank the 'T'-separated 11:58 row ahead of the
    # space-separated 11:59 row; chronological selection must still
    # pick 11:59. The naive 11:57 row is skipped entirely: naive stored
    # timestamps are never guessed to be UTC.
    for open_time, close in [
        (NOW - timedelta(minutes=2), 98.0),  # stored as ...T11:58:00+00:00
        (NOW - timedelta(minutes=1), 99.0),  # rewritten below (space sep)
        (NOW - timedelta(minutes=3), 100.0),  # rewritten below (naive, skipped)
    ]:
        save_candle(
            Candle(
                symbol="BTCUSDT",
                timeframe="1m",
                open=close,
                high=close,
                low=close,
                close=close,
                volume=1.0,
                timestamp=open_time,
            )
        )

    from app.database.connection import get_connection

    connection = get_connection()
    try:
        connection.execute(
            "UPDATE market_candles "
            "SET timestamp = '2026-12-01 11:59:00+00:00' "
            "WHERE symbol = 'BTCUSDT' AND timeframe = '1m' AND close = 99.0"
        )
        connection.execute(
            "UPDATE market_candles "
            "SET timestamp = '2026-12-01T11:57:00' "
            "WHERE symbol = 'BTCUSDT' AND timeframe = '1m' AND close = 100.0"
        )
        connection.commit()
    finally:
        connection.close()

    provider = DatabaseMarkPriceProvider()

    # Latest eligible candle closes exactly at NOW (open 11:59 + 1m),
    # regardless of its space-separated stored representation.
    assert provider.get_mark_quote(
        "BTCUSDT", evaluation_time=NOW
    ) == MarkQuote(99.0, NOW)


def test_database_mark_provider_skips_naive_stored_timestamps():
    # A naive stored timestamp carries no zone information; it must be
    # skipped (fail-closed), never interpreted as UTC. The newest
    # eligible row is naive, so the older aware row wins instead.
    for open_time, close in [
        (NOW - timedelta(minutes=2), 98.0),
        (NOW - timedelta(minutes=1), 99.0),  # rewritten naive below
    ]:
        save_candle(
            Candle(
                symbol="BTCUSDT",
                timeframe="1m",
                open=close,
                high=close,
                low=close,
                close=close,
                volume=1.0,
                timestamp=open_time,
            )
        )
    save_candle(
        Candle(
            symbol="ETHUSDT",
            timeframe="1m",
            open=42.0,
            high=42.0,
            low=42.0,
            close=42.0,
            volume=1.0,
            timestamp=NOW - timedelta(minutes=1),
        )
    )

    from app.database.connection import get_connection

    connection = get_connection()
    try:
        connection.execute(
            "UPDATE market_candles "
            "SET timestamp = '2026-12-01T11:59:00' "
            "WHERE symbol = 'BTCUSDT' AND timeframe = '1m' AND close = 99.0"
        )
        connection.execute(
            "UPDATE market_candles "
            "SET timestamp = '2026-12-01T11:59:00' "
            "WHERE symbol = 'ETHUSDT' AND timeframe = '1m'"
        )
        connection.commit()
    finally:
        connection.close()

    provider = DatabaseMarkPriceProvider()

    assert provider.get_mark_quote(
        "BTCUSDT", evaluation_time=NOW
    ) == MarkQuote(98.0, NOW - timedelta(minutes=1))

    # Only a naive candle exists for ETHUSDT: no eligible quote.
    assert (
        provider.get_mark_quote("ETHUSDT", evaluation_time=NOW) is None
    )


def test_database_mark_provider_finds_newest_eligible_beyond_string_order_limit():
    # Regression: 600 'T'-separated older rows all sort lexicographically
    # above a space-separated newest row ('T' > ' '). A SQL
    # ORDER BY timestamp DESC LIMIT 500 fetch would exclude the newest
    # eligible candle; Python-side parsed-time selection must find it.
    from app.database.models import save_candles

    decoys = [
        Candle(
            symbol="BTCUSDT",
            timeframe="1m",
            open=100.0,
            high=100.0,
            low=100.0,
            close=100.0 + i,
            volume=1.0,
            timestamp=NOW - timedelta(minutes=3 + i),
        )
        for i in range(600)
    ]
    save_candles(decoys)
    save_candle(
        Candle(
            symbol="BTCUSDT",
            timeframe="1m",
            open=999.0,
            high=999.0,
            low=999.0,
            close=999.0,
            volume=1.0,
            timestamp=NOW - timedelta(minutes=1),
        )
    )

    from app.database.connection import get_connection

    connection = get_connection()
    try:
        connection.execute(
            "UPDATE market_candles "
            "SET timestamp = '2026-12-01 11:59:00+00:00' "
            "WHERE symbol = 'BTCUSDT' AND timeframe = '1m' AND close = 999.0"
        )
        connection.commit()
    finally:
        connection.close()

    provider = DatabaseMarkPriceProvider()

    assert provider.get_mark_quote(
        "BTCUSDT", evaluation_time=NOW
    ) == MarkQuote(999.0, NOW)


def test_database_mark_provider_skips_unparseable_close_values():
    for open_time, close in [
        (NOW - timedelta(minutes=2), 98.0),
        (NOW - timedelta(minutes=1), 99.0),  # close corrupted below
    ]:
        save_candle(
            Candle(
                symbol="BTCUSDT",
                timeframe="1m",
                open=close,
                high=close,
                low=close,
                close=close,
                volume=1.0,
                timestamp=open_time,
            )
        )

    from app.database.connection import get_connection

    connection = get_connection()
    try:
        connection.execute(
            "UPDATE market_candles SET close = 'not-a-price' "
            "WHERE symbol = 'BTCUSDT' AND timeframe = '1m' AND close = 99.0"
        )
        connection.commit()
    finally:
        connection.close()

    provider = DatabaseMarkPriceProvider()

    assert provider.get_mark_quote(
        "BTCUSDT", evaluation_time=NOW
    ) == MarkQuote(98.0, NOW - timedelta(minutes=1))


def test_bootstrap_uses_database_provider_and_one_timeframe_age_default():
    engine = create_paper_trading_engine(initial_cash=10_000.0)

    assert isinstance(engine.mark_price_provider, DatabaseMarkPriceProvider)
    assert engine.mark_price_provider.timeframe == "1m"
    # Default freshness window is exactly one configured timeframe.
    assert engine.max_mark_age == timedelta(minutes=1)


def test_bootstrap_accepts_custom_provider_and_mark_age():
    provider = StaticMarkPriceProvider({})
    max_age = timedelta(seconds=15)

    engine = create_paper_trading_engine(
        initial_cash=10_000.0,
        mark_price_provider=provider,
        max_mark_age=max_age,
    )

    assert engine.mark_price_provider is provider
    assert engine.max_mark_age == max_age


class LongThenFlat:
    def generate_signal(self, *, symbol, candles):
        if len(candles) == 1:
            return type("Signal", (), {"side": "LONG", "atr": 2.0, "price": candles[-1].close})()
        return type("Signal", (), {"side": "FLAT", "atr": None})()


def test_deferred_stale_mark_fails_intent_and_reconciliation_is_unchanged():
    stale_provider = StaticMarkPriceProvider(
        {"BTCUSDT": MarkQuote(price=100.0, timestamp=NOW - timedelta(minutes=2))}
    )
    engine = make_engine(provider=stale_provider)
    seed_long_position(engine)
    runner = PaperTradingRunner(
        execution_engine=engine,
        stop_policy=StopPolicy(atr_multiplier=1.5),
        defer_execution=True,
    )
    initialize_trade_journal()
    bars = [
        {
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "timeframe": "1m",
            "timestamp": NOW,
        },
        {
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "timeframe": "1m",
            "timestamp": NOW + timedelta(minutes=1),
        },
    ]

    first = runner.process_candles(
        symbol="ETHUSDT",
        candles=bars[:1],
        strategy=LongThenFlat(),
        timestamp=NOW,
    )
    result = runner.process_candles(
        symbol="ETHUSDT",
        candles=bars,
        strategy=LongThenFlat(),
        timestamp=NOW + timedelta(minutes=1),
    )

    stored = load_pending_intents(status="FAILED")
    assert first.action == "PERSISTED_INTENT"
    assert result.action == "INTENT_FAILED"
    assert len(stored) == 1
    assert stored[0].status == "FAILED"
    assert load_pending_intents(status="EXECUTING") == []
    assert engine.position_manager.get_position("ETHUSDT") is None
    assert load_broker_orders() == []

    report = reconcile_trading_state(
        broker=engine.broker,
        position_manager=engine.position_manager,
    )
    assert report.changed is False


# ---------------------------------------------------------------------------
# Mark-age boundary (exact maximum accepted; one microsecond beyond fails)
# ---------------------------------------------------------------------------


def test_mark_age_exactly_at_maximum_is_accepted():
    provider = StaticMarkPriceProvider(
        {
            "BTCUSDT": MarkQuote(
                price=100.0, timestamp=NOW - timedelta(minutes=1)
            )
        }
    )
    engine = make_engine(provider=provider, max_mark_age=timedelta(minutes=1))
    seed_long_position(engine)

    result = open_long(engine, symbol="ETHUSDT")

    assert result.result.success
    assert engine.position_manager.get_position("ETHUSDT") is not None


def test_mark_age_one_microsecond_beyond_maximum_fails_closed():
    provider = StaticMarkPriceProvider(
        {
            "BTCUSDT": MarkQuote(
                price=100.0,
                timestamp=NOW - timedelta(minutes=1, microseconds=1),
            )
        }
    )
    engine = make_engine(provider=provider, max_mark_age=timedelta(minutes=1))
    seed_long_position(engine)

    assert_fail_closed(engine)


# ---------------------------------------------------------------------------
# Broker overflow / non-finite arithmetic
# ---------------------------------------------------------------------------


def test_broker_portfolio_equity_rejects_nonfinite_quantity_and_overflow():
    broker = PaperBroker(initial_cash=1_000.0)
    broker.positions["BTCUSDT"] = math.inf
    with pytest.raises(PortfolioEquityError):
        broker.portfolio_equity(mark_prices={"BTCUSDT": 100.0})

    broker = PaperBroker(initial_cash=1_000.0)
    broker.positions["BTCUSDT"] = 1e308
    with pytest.raises(PortfolioEquityError):
        broker.portfolio_equity(mark_prices={"BTCUSDT": 1e308})

    broker = PaperBroker(initial_cash=1e308)
    broker.positions["BTCUSDT"] = 1e308
    broker.positions["ETHUSDT"] = 1e308
    with pytest.raises(PortfolioEquityError):
        broker.portfolio_equity(
            mark_prices={"BTCUSDT": 1.0, "ETHUSDT": 1.0}
        )


# ---------------------------------------------------------------------------
# Holdings-consistency variants (pre-entry)
# ---------------------------------------------------------------------------


def test_position_record_without_broker_holding_fails_closed():
    engine = make_engine(
        provider=StaticMarkPriceProvider(
            {"BTCUSDT": MarkQuote(price=100.0, timestamp=NOW)}
        )
    )
    engine.position_manager.restore_position(
        Position(
            symbol="BTCUSDT",
            side="LONG",
            quantity=50.0,
            entry_price=100.0,
            entry_time=NOW,
            trade_id="pm-only",
        )
    )
    engine.risk_manager.restore_open_positions(1)

    assert_fail_closed(engine, message="holdings mismatch")


def test_holdings_sign_mismatch_fails_closed():
    engine = make_engine(
        provider=StaticMarkPriceProvider(
            {"BTCUSDT": MarkQuote(price=100.0, timestamp=NOW)}
        )
    )
    engine.broker.cash -= 5_000.0
    engine.broker.positions["BTCUSDT"] = -50.0
    engine.position_manager.restore_position(
        Position(
            symbol="BTCUSDT",
            side="LONG",
            quantity=50.0,
            entry_price=100.0,
            entry_time=NOW,
            trade_id="sign-mismatch",
        )
    )
    engine.risk_manager.restore_open_positions(1)

    assert_fail_closed(engine, message="holdings mismatch")


def test_holdings_quantity_mismatch_fails_closed():
    engine = make_engine(
        provider=StaticMarkPriceProvider(
            {"BTCUSDT": MarkQuote(price=100.0, timestamp=NOW)}
        )
    )
    engine.broker.cash -= 4_000.0
    engine.broker.positions["BTCUSDT"] = 40.0
    engine.position_manager.restore_position(
        Position(
            symbol="BTCUSDT",
            side="LONG",
            quantity=50.0,
            entry_price=100.0,
            entry_time=NOW,
            trade_id="qty-mismatch",
        )
    )
    engine.risk_manager.restore_open_positions(1)

    assert_fail_closed(engine, message="holdings mismatch")


# ---------------------------------------------------------------------------
# Startup holdings validation (bootstrap, both execution modes)
# ---------------------------------------------------------------------------


def test_bootstrap_loads_mismatched_persisted_holdings_without_bypassing_reconciliation():
    # Bootstrap no longer fails closed on mismatched persisted holdings:
    # startup crash-state validation belongs to reconcile_trading_state(),
    # which runs AFTER create_paper_trading_engine().
    broker = PaperBroker(initial_cash=10_000.0)
    broker.positions["BTCUSDT"] = 50.0
    broker.save_state()

    engine = create_paper_trading_engine(initial_cash=10_000.0)

    assert engine.broker.positions["BTCUSDT"] == pytest.approx(50.0)
    assert engine.position_manager.get_position("BTCUSDT") is None

    # But every new entry still fails closed via ExecutionEngine's
    # pre-entry holdings consistency check.
    with pytest.raises(PortfolioEquityError, match="holdings mismatch"):
        engine.open_position(
            symbol="BTCUSDT",
            side="LONG",
            entry_price=100.0,
            stop_price=90.0,
            timestamp=NOW,
        )


def test_bootstrap_accepts_matching_persisted_holdings():
    broker = PaperBroker(initial_cash=10_000.0)
    broker.positions["BTCUSDT"] = 50.0
    broker.save_state()
    save_position(
        Position(
            symbol="BTCUSDT",
            side="LONG",
            quantity=50.0,
            entry_price=100.0,
            entry_time=NOW,
        )
    )

    engine = create_paper_trading_engine(initial_cash=10_000.0)

    assert engine.broker.positions["BTCUSDT"] == pytest.approx(50.0)
    assert engine.position_manager.get_position("BTCUSDT") is not None


def test_bootstrap_restores_pm_positions_without_persisted_broker_state():
    # No persisted broker state: PositionManager positions are restored
    # as-is (pre-existing bootstrap semantics); the startup cross-check
    # applies only when persisted broker state was loaded. The pre-entry
    # check in ExecutionEngine still guards every subsequent open.
    save_position(
        Position(
            symbol="BTCUSDT",
            side="LONG",
            quantity=2.0,
            entry_price=100.0,
            entry_time=NOW,
        )
    )

    engine = create_paper_trading_engine(initial_cash=10_000.0)

    assert engine.position_manager.get_position("BTCUSDT") is not None
    assert engine.broker.positions == {}

    # Documented semantics: a close is refused while the broker holding
    # for that symbol disagrees with its PositionManager record (here
    # the broker is flat), and NEW ENTRIES are rejected until holdings
    # agree again. Bootstrap reconstructs neither broker holdings nor
    # cash/account state to force agreement.
    with pytest.raises(PortfolioEquityError, match="holdings mismatch"):
        engine.open_position(
            symbol="ETHUSDT",
            side="LONG",
            entry_price=100.0,
            stop_price=98.0,
            timestamp=NOW,
        )
    assert engine.position_manager.get_position("ETHUSDT") is None
    assert load_broker_orders() == []


# ---------------------------------------------------------------------------
# Legacy + orchestrator failure behavior
# ---------------------------------------------------------------------------


def _eth_bar(timestamp):
    return {
        "open": 100.0,
        "high": 101.0,
        "low": 99.0,
        "close": 100.0,
        "timeframe": "1m",
        "timestamp": timestamp,
    }


def test_legacy_open_failure_propagates_without_side_effects():
    engine = make_engine(provider=None)
    seed_long_position(engine)
    runner = PaperTradingRunner(
        execution_engine=engine,
        stop_policy=StopPolicy(atr_multiplier=1.5),
        defer_execution=False,
    )
    state_before = deepcopy(engine.risk_manager.state)
    orders_before = load_broker_orders()

    with pytest.raises(PortfolioEquityError):
        runner.process_candles(
            symbol="ETHUSDT",
            candles=[_eth_bar(NOW)],
            strategy=LongThenFlat(),
            timestamp=NOW,
        )

    assert load_broker_orders() == orders_before
    assert engine.position_manager.get_position("ETHUSDT") is None
    assert engine.risk_manager.state == state_before


def test_orchestrator_rejects_symbol_on_portfolio_equity_error():
    import asyncio

    from app.trading.orchestrator import TradingOrchestrator

    class FakeCollector:
        async def collect_once(self):
            return None

    class FailingService:
        def process_symbol(self, *, symbol, strategy, timestamp):
            raise PortfolioEquityError(
                "missing mark quote for open position: BTCUSDT"
            )

    orchestrator = TradingOrchestrator(
        collector=FakeCollector(),
        trading_service=FailingService(),
        strategies={"ETHUSDT": object()},
        interval_seconds=60,
    )

    results = asyncio.run(orchestrator.run_once(timestamp=NOW))

    assert results["ETHUSDT"].action == "REJECT"
    assert results["ETHUSDT"].reason == "trading service error"


# ---------------------------------------------------------------------------
# Deferred successor boundary + reversal closed_trade_id preservation
# ---------------------------------------------------------------------------


def test_deferred_successor_open_uses_previous_candle_close_boundary():
    # The BTC mark timestamp is the successor candle's open (NOW+1m):
    # exactly the previous candle's close, age zero at execution. The
    # successor candle's own eventual close is never used as a mark.
    successor = NOW + timedelta(minutes=1)
    provider = StaticMarkPriceProvider(
        {"BTCUSDT": MarkQuote(price=100.0, timestamp=successor)}
    )
    engine = make_engine(provider=provider)
    seed_long_position(engine)
    runner = PaperTradingRunner(
        execution_engine=engine,
        stop_policy=StopPolicy(atr_multiplier=1.5),
        defer_execution=True,
    )
    initialize_trade_journal()
    bars = [_eth_bar(NOW), _eth_bar(successor)]

    first = runner.process_candles(
        symbol="ETHUSDT",
        candles=bars[:1],
        strategy=LongThenFlat(),
        timestamp=NOW,
    )
    result = runner.process_candles(
        symbol="ETHUSDT",
        candles=bars,
        strategy=LongThenFlat(),
        timestamp=successor,
    )

    assert first.action == "PERSISTED_INTENT"
    assert result.action == "INTENT_EXECUTED"
    assert engine.position_manager.get_position("ETHUSDT") is not None
    assert load_pending_intents(status="EXECUTING") == []
    assert load_pending_intents(status="FAILED") == []
    # Provider was evaluated at the successor candle's open timestamp.
    assert provider.evaluation_times == [successor]


def test_deferred_reversal_close_preserved_when_open_fails_on_missing_mark():
    provider = StaticMarkPriceProvider({})  # no BTCUSDT mark available
    engine = make_engine(provider=provider)

    short = engine.open_position(
        symbol="ETHUSDT",
        side="SHORT",
        entry_price=100.0,
        stop_price=102.0,
        timestamp=NOW,
    )
    assert short.result.success
    seed_long_position(engine, symbol="BTCUSDT")

    runner = PaperTradingRunner(
        execution_engine=engine,
        stop_policy=StopPolicy(atr_multiplier=1.5),
        defer_execution=True,
    )
    initialize_trade_journal()
    successor = NOW + timedelta(minutes=1)
    bars = [_eth_bar(NOW), _eth_bar(successor)]

    first = runner.process_candles(
        symbol="ETHUSDT",
        candles=bars[:1],
        strategy=LongThenFlat(),
        timestamp=NOW,
    )
    result = runner.process_candles(
        symbol="ETHUSDT",
        candles=bars,
        strategy=LongThenFlat(),
        timestamp=successor,
    )

    assert first.action == "PERSISTED_INTENT"
    assert result.action == "INTENT_FAILED"

    failed = load_pending_intents(status="FAILED")
    assert len(failed) == 1
    assert failed[0].closed_trade_id
    assert "reversal close completed" in failed[0].reason
    assert load_pending_intents(status="EXECUTING") == []

    # Reversal close committed; the open leg never reached the broker.
    assert engine.position_manager.get_position("ETHUSDT") is None
    assert engine.position_manager.get_position("BTCUSDT") is not None
    order_ids = [order["order_id"] for order in load_broker_orders()]
    assert any(str(order_id).endswith(":close") for order_id in order_ids)
    assert not any(str(order_id).endswith(":open") for order_id in order_ids)


# ---------------------------------------------------------------------------
# Final corrections: timestamp validation with max_mark_age=None
# ---------------------------------------------------------------------------


def test_naive_evaluation_timestamp_rejected_with_open_other_position():
    engine = make_engine(provider=None, max_mark_age=None)
    seed_long_position(engine)
    state_before = deepcopy(engine.risk_manager.state)

    with pytest.raises(PortfolioEquityError, match="timezone-aware timestamp"):
        open_long(
            engine,
            symbol="ETHUSDT",
            timestamp=NOW.replace(tzinfo=None),
        )

    assert load_broker_orders() == []
    assert engine.position_manager.get_position("ETHUSDT") is None
    assert engine.risk_manager.state == state_before


def test_naive_evaluation_timestamp_rejected_flat_book():
    engine = make_engine(provider=None, max_mark_age=None)

    with pytest.raises(PortfolioEquityError, match="timezone-aware timestamp"):
        open_long(
            engine,
            symbol="BTCUSDT",
            timestamp=NOW.replace(tzinfo=None),
        )

    assert load_broker_orders() == []
    assert engine.position_manager.get_position("BTCUSDT") is None


@pytest.mark.parametrize(
    "quote_timestamp",
    [
        NOW.replace(tzinfo=None),  # naive
        NOW + timedelta(seconds=1),  # future
        "not-a-datetime",  # not a datetime at all
    ],
)
def test_mark_quote_timestamp_validation_with_no_max_mark_age(quote_timestamp):
    # max_mark_age=None disables staleness only: naive and future mark
    # timestamps must still fail closed.
    provider = StaticMarkPriceProvider(
        {"BTCUSDT": MarkQuote(price=100.0, timestamp=quote_timestamp)}
    )
    engine = make_engine(provider=provider, max_mark_age=None)
    seed_long_position(engine)

    assert_fail_closed(engine)


def test_mark_quote_at_evaluation_time_accepted_with_no_max_mark_age():
    provider = StaticMarkPriceProvider(
        {"BTCUSDT": MarkQuote(price=100.0, timestamp=NOW)}
    )
    engine = make_engine(provider=provider, max_mark_age=None)
    seed_long_position(engine)

    assert open_long(engine, symbol="ETHUSDT").result.success


def test_ancient_mark_accepted_with_no_max_mark_age():
    # Staleness is the only limit max_mark_age=None disables.
    provider = StaticMarkPriceProvider(
        {
            "BTCUSDT": MarkQuote(
                price=100.0, timestamp=NOW - timedelta(days=365)
            )
        }
    )
    engine = make_engine(provider=provider, max_mark_age=None)
    seed_long_position(engine)

    assert open_long(engine, symbol="ETHUSDT").result.success


# ---------------------------------------------------------------------------
# Final corrections: timeframe validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "0m",
        "0s",
        "0h",
        "0d",
        "",
        "m",
        "1",
        "1x",
        "-1m",
        "1.5m",
        " 1m",
        "1m ",
        "1M",
        None,
        5,
    ],
)
def test_timeframe_delta_rejects_zero_and_malformed(bad):
    with pytest.raises(ValueError):
        timeframe_delta(bad)


@pytest.mark.parametrize(
    "good,expected",
    [
        ("1s", timedelta(seconds=1)),
        ("5m", timedelta(minutes=5)),
        ("1h", timedelta(hours=1)),
        ("2d", timedelta(days=2)),
        ("90m", timedelta(minutes=90)),
    ],
)
def test_timeframe_delta_accepts_valid(good, expected):
    assert timeframe_delta(good) == expected


def test_database_provider_rejects_zero_timeframe():
    with pytest.raises(ValueError):
        DatabaseMarkPriceProvider(timeframe="0m")


# ---------------------------------------------------------------------------
# Final corrections: broker cash/quantity input validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cash", [True, False, "1000.0", None, [1000.0]])
def test_portfolio_equity_rejects_invalid_cash(cash):
    broker = PaperBroker(initial_cash=1_000.0)
    broker.cash = cash

    with pytest.raises(PortfolioEquityError):
        broker.portfolio_equity(mark_prices={})


@pytest.mark.parametrize("quantity", [True, False, "50.0", None, [50.0]])
def test_portfolio_equity_rejects_invalid_quantity(quantity):
    broker = PaperBroker(initial_cash=1_000.0)
    broker.positions["BTCUSDT"] = quantity

    with pytest.raises(PortfolioEquityError):
        broker.portfolio_equity(mark_prices={"BTCUSDT": 100.0})


def test_portfolio_equity_accepts_int_cash_and_quantity():
    broker = PaperBroker(initial_cash=1_000)
    broker.positions["BTCUSDT"] = 2

    assert broker.portfolio_equity(mark_prices={"BTCUSDT": 100}) == 1_200.0


@pytest.mark.parametrize(
    "quantity",
    ["50.0", True, False, None, math.nan, math.inf, -math.inf],
)
def test_verify_holdings_consistency_rejects_malformed_broker_quantities(
    quantity,
):
    broker = PaperBroker(initial_cash=1_000.0)
    broker.positions["BTCUSDT"] = quantity

    with pytest.raises(PortfolioEquityError):
        verify_holdings_consistency(broker, PositionManager())


def test_verify_holdings_consistency_rejects_string_quantity_on_entry():
    engine = make_engine(provider=StaticMarkPriceProvider({}))
    engine.broker.positions["BTCUSDT"] = "50.0"

    assert_fail_closed(engine, message="must be numeric")


# ---------------------------------------------------------------------------
# Final corrections: same-symbol exit consistency
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("broker_quantity", [40.0, 60.0, 0.0, -50.0])
def test_close_refused_when_broker_quantity_disagrees_with_record(
    broker_quantity,
):
    engine = make_engine(provider=StaticMarkPriceProvider({}))
    seed_long_position(engine)  # PositionManager record: LONG 50.0
    engine.broker.positions["BTCUSDT"] = broker_quantity
    cash_before = engine.broker.cash
    state_before = deepcopy(engine.risk_manager.state)

    result = engine.close_position(
        symbol="BTCUSDT", exit_price=110.0, timestamp=NOW
    )

    assert result.result.success is False
    assert "holdings mismatch" in result.result.reason
    assert engine.position_manager.get_position("BTCUSDT") is not None
    assert engine.broker.positions["BTCUSDT"] == broker_quantity
    assert engine.broker.cash == cash_before
    assert engine.risk_manager.state == state_before
    assert load_broker_orders() == []


def test_close_refused_when_broker_holding_missing():
    engine = make_engine(provider=StaticMarkPriceProvider({}))
    seed_long_position(engine)
    del engine.broker.positions["BTCUSDT"]

    result = engine.close_position(
        symbol="BTCUSDT", exit_price=110.0, timestamp=NOW
    )

    assert result.result.success is False
    assert "holdings mismatch" in result.result.reason
    assert engine.position_manager.get_position("BTCUSDT") is not None
    assert load_broker_orders() == []


def test_partial_close_refused_when_broker_quantity_disagrees():
    engine = make_engine(provider=StaticMarkPriceProvider({}))
    seed_long_position(engine)
    engine.broker.positions["BTCUSDT"] = 40.0

    result = engine.close_position(
        symbol="BTCUSDT", exit_price=110.0, timestamp=NOW, quantity=10.0
    )

    assert result.result.success is False
    assert "holdings mismatch" in result.result.reason
    assert engine.position_manager.get_position("BTCUSDT") is not None
    assert load_broker_orders() == []


def test_close_not_blocked_by_other_symbol_mismatch_or_missing_mark():
    # Exit consistency is same-symbol only: another symbol with a
    # broker-only holding (and no available mark) must not block the
    # BTCUSDT exit when BTCUSDT holdings agree.
    provider = StaticMarkPriceProvider({})
    engine = make_engine(provider=provider)
    seed_long_position(engine)
    engine.broker.positions["ETHUSDT"] = 10.0

    result = engine.close_position(
        symbol="BTCUSDT", exit_price=110.0, timestamp=NOW
    )

    assert result.result.success
    assert engine.position_manager.get_position("BTCUSDT") is None
    assert provider.requested == []


def test_short_close_succeeds_when_holdings_match():
    engine = make_engine(provider=StaticMarkPriceProvider({}))
    engine.broker.cash += 5_000.0
    engine.broker.positions["BTCUSDT"] = -50.0
    engine.position_manager.restore_position(
        Position(
            symbol="BTCUSDT",
            side="SHORT",
            quantity=50.0,
            entry_price=100.0,
            entry_time=NOW,
            trade_id="seed-short",
        )
    )
    engine.risk_manager.restore_open_positions(1)

    result = engine.close_position(
        symbol="BTCUSDT", exit_price=90.0, timestamp=NOW
    )

    assert result.result.success
    assert engine.position_manager.get_position("BTCUSDT") is None


def test_deferred_reversal_close_refused_on_same_symbol_mismatch():
    provider = StaticMarkPriceProvider(
        {"BTCUSDT": MarkQuote(price=100.0, timestamp=NOW)}
    )
    engine = make_engine(provider=provider)

    short = engine.open_position(
        symbol="ETHUSDT",
        side="SHORT",
        entry_price=100.0,
        stop_price=102.0,
        timestamp=NOW,
    )
    assert short.result.success
    # Broker ETHUSDT holding now disagrees with the SHORT 50.0 record.
    engine.broker.positions["ETHUSDT"] = -40.0
    orders_before = load_broker_orders()

    runner = PaperTradingRunner(
        execution_engine=engine,
        stop_policy=StopPolicy(atr_multiplier=1.5),
        defer_execution=True,
    )
    initialize_trade_journal()
    successor = NOW + timedelta(minutes=1)
    bars = [_eth_bar(NOW), _eth_bar(successor)]

    first = runner.process_candles(
        symbol="ETHUSDT",
        candles=bars[:1],
        strategy=LongThenFlat(),
        timestamp=NOW,
    )
    result = runner.process_candles(
        symbol="ETHUSDT",
        candles=bars,
        strategy=LongThenFlat(),
        timestamp=successor,
    )

    assert first.action == "PERSISTED_INTENT"
    assert result.action == "INTENT_FAILED"

    failed = load_pending_intents(status="FAILED")
    assert len(failed) == 1
    assert "holdings mismatch" in failed[0].reason
    assert load_pending_intents(status="EXECUTING") == []

    # The mismatched close never reached the broker; the SHORT record
    # and the (disagreeing) broker holding are both preserved.
    assert load_broker_orders() == orders_before
    assert engine.position_manager.get_position("ETHUSDT") is not None
    assert engine.broker.positions["ETHUSDT"] == -40.0
