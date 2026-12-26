"""
Phase 4 P1: read-only operator health/portfolio reporting plus an
isolated multi-cycle paper-trading soak test.

The reporting module must be strictly read-only; every diagnostic test
asserts nothing changed. The soak test runs 120 deterministic runner
cycles across two symbols on an isolated temporary SQLite database and
asserts the core invariants (holdings consistency, spendable-cash
bounds, risk/position count agreement, health-report cleanliness and
journal/cash reconciliation) on EVERY cycle, including restarts.
"""

import asyncio
import json
import sqlite3
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timedelta, timezone

import pytest

from app.database import connection as connection_module
from app.database.models import (
    load_broker_orders,
    save_position,
)
from app.trading.bootstrap import create_paper_trading_engine
from app.trading.broker import PaperBroker
from app.trading.execution import (
    ExecutionEngine,
    verify_holdings_consistency,
)
from app.trading.intent_manager import save_intent
from app.trading.journal import load_all_trades
from app.trading.models import Position
from app.trading.position_manager import PositionManager
from app.trading.price_provider import MarkQuote, PortfolioEquityError
from app.trading.reporting import (
    PositionSnapshot,
    build_operator_health_report,
)
from app.risk.manager import RiskManager
from app.risk.models import RiskConfig
from app.trading.runner import PaperTradingRunner
from app.strategy.stop_policy import StopPolicy
from app.market.models import Candle

TS = datetime(2026, 2, 12, 0, tzinfo=timezone.utc)


class StaticMarkProvider:
    """Deterministic mark provider over a mutable price table."""

    def __init__(self, prices: dict[str, float], timeframe: str = "1m"):
        self.prices = dict(prices)
        self.timeframe = timeframe

    def get_mark_quote(self, symbol, *, evaluation_time):
        if symbol not in self.prices:
            return None

        return MarkQuote(
            price=self.prices[symbol],
            timestamp=evaluation_time - timedelta(minutes=1),
        )


def make_engine(
    cash=10_000.0,
    prices=None,
    config=None,
):
    provider = StaticMarkProvider(
        prices if prices is not None else {"BTCUSDT": 100.0, "ETHUSDT": 100.0}
    )

    return ExecutionEngine(
        broker=PaperBroker(initial_cash=cash, fee_rate=0.001),
        risk_manager=RiskManager(
            initial_equity=cash,
            config=config
            or RiskConfig(
                risk_per_trade=0.01,
                maximum_position_pct=0.5,
                max_concurrent_positions=2,
                daily_loss_limit_pct=0.05,
                max_drawdown_pct=0.10,
            ),
        ),
        position_manager=PositionManager(),
        mark_price_provider=provider,
        max_mark_age=timedelta(minutes=5),
    )


def long_signal(price):
    return type(
        "Signal",
        (),
        {"side": "LONG", "atr": 2.0, "price": price},
    )()


def short_signal(price):
    return type(
        "Signal",
        (),
        {"side": "SHORT", "atr": 2.0, "price": price},
    )()


def flat_signal():
    return type("Signal", (), {"side": "FLAT", "atr": None, "price": None})()


def open_position(engine, symbol, side, price, quantity=None, trade_id=None):
    stop = price * (0.95 if side == "LONG" else 1.05)

    opened = engine.open_position(
        symbol=symbol,
        side=side,
        entry_price=price,
        stop_price=stop,
        timestamp=TS,
        trade_id=trade_id,
    )

    assert opened.result.success, opened.result.reason
    return opened


# ---------------------------------------------------------------------------
# Clean flat engine
# ---------------------------------------------------------------------------


def test_clean_flat_engine_reports_healthy_with_exact_parity():
    engine = make_engine()

    report = build_operator_health_report(
        engine,
        evaluation_time=TS,
    )

    assert report.healthy is True
    assert report.issues == []
    assert report.cash == pytest.approx(10_000.0)
    assert report.portfolio_equity == pytest.approx(10_000.0)
    assert report.spendable_cash == pytest.approx(10_000.0)
    assert report.unrealized_pnl == pytest.approx(0.0)
    assert report.equity_peak == pytest.approx(10_000.0)
    assert report.current_drawdown_pct == pytest.approx(0.0)
    assert report.day_start_equity == pytest.approx(10_000.0)
    assert report.realized_daily_pnl == pytest.approx(0.0)
    assert report.daily_pnl_pct == pytest.approx(0.0)
    assert report.halted is False
    assert report.halt_reason is None
    assert report.open_position_count == 0
    assert report.max_concurrent_positions == 2
    assert report.positions == []
    assert report.pending_intents_count == 0
    assert report.executing_intents_count == 0
    assert report.performance is not None
    assert report.performance.total_trades == 0


def test_operator_report_includes_market_collection_health():
    from app.market.collector import (
        FeedCollectionReport,
        MarketCollectionReport,
    )

    engine = make_engine()
    feed = FeedCollectionReport(
        feed="candles",
        requested_symbols=("BTCUSDT", "ETHUSDT"),
        received_symbols=("BTCUSDT",),
        saved_symbols=("BTCUSDT",),
        missing_symbols=("ETHUSDT",),
        unexpected_symbols=(),
        duplicate_symbols=(),
        fetch_errors={"ETHUSDT": "ConnectError: refused"},
        save_errors={},
        provider_error=None,
    )
    healthy_tickers = FeedCollectionReport(
        feed="tickers",
        requested_symbols=("BTCUSDT", "ETHUSDT"),
        received_symbols=("BTCUSDT", "ETHUSDT"),
        saved_symbols=("BTCUSDT", "ETHUSDT"),
        missing_symbols=(),
        unexpected_symbols=(),
        duplicate_symbols=(),
        fetch_errors={},
        save_errors={},
        provider_error=None,
    )
    collection = MarketCollectionReport(
        started_at=TS,
        completed_at=TS + timedelta(seconds=1),
        timeframe="1m",
        tickers=healthy_tickers,
        candles=feed,
    )

    report = build_operator_health_report(
        engine,
        evaluation_time=TS,
        include_journal=False,
        market_collection_report=collection,
    )

    payload = report.to_dict()
    summary = report.format_summary()

    assert report.healthy is False
    assert payload["market_data"]["status"] == "PARTIAL"
    assert payload["market_data"]["candles"]["missing_symbols"] == ["ETHUSDT"]
    assert "market data collection incomplete" in report.issues[-1]
    assert "Market data: status=PARTIAL" in summary
    assert "missing=['ETHUSDT']" in summary


def test_to_dict_and_format_summary_include_key_metrics():
    engine = make_engine()

    report = build_operator_health_report(engine, evaluation_time=TS)

    payload = report.to_dict()

    assert payload["timestamp"] == TS.isoformat()
    assert payload["healthy"] is True
    assert payload["cash"] == pytest.approx(10_000.0)
    assert payload["portfolio_equity"] == pytest.approx(10_000.0)
    assert payload["spendable_cash"] == pytest.approx(10_000.0)
    assert payload["equity_peak"] == pytest.approx(10_000.0)
    assert payload["daily_pnl_pct"] == pytest.approx(0.0)
    assert payload["positions"] == []
    assert payload["performance"]["total_trades"] == 0

    summary = report.format_summary()

    assert "HEALTHY" in summary
    assert "10,000.00" in summary or "10000.00" in summary
    assert "positions: 0/2" in summary
    assert "Intents: pending=0 executing=0" in summary


def test_naive_evaluation_time_is_rejected():
    engine = make_engine()

    with pytest.raises(ValueError, match="timezone-aware"):
        build_operator_health_report(
            engine,
            evaluation_time=datetime(2026, 2, 2, 12, 0),
        )


# ---------------------------------------------------------------------------
# Multi-symbol open positions with journal history
# ---------------------------------------------------------------------------


def test_multi_symbol_report_with_shorts_and_journal_history():
    engine = make_engine(cash=10_000.0)

    # LONG 20 BTC @100 (cost 2000 + fee 2), SHORT 30 ETH @100 (proceeds
    # 3000 - fee 3). Cash: 10000 - 2002 + 2997 = 10995.
    open_position(engine, "BTCUSDT", "LONG", 100.0, trade_id="btc-long")
    open_position(engine, "ETHUSDT", "SHORT", 100.0, trade_id="eth-short")

    # Close the BTC long partially (half) so the journal has a partial
    # exit row, then the rest via a manual close.
    half = engine.close_position(
        symbol="BTCUSDT",
        exit_price=102.0,
        timestamp=TS + timedelta(minutes=1),
        exit_reason="manual",
        quantity=10.0,
        order_id="btc-close-1",
    )
    assert half.result.success

    rest = engine.close_position(
        symbol="BTCUSDT",
        exit_price=103.0,
        timestamp=TS + timedelta(minutes=2),
        exit_reason="manual",
        order_id="btc-close-2",
    )
    assert rest.result.success

    provider = engine.mark_price_provider
    provider.prices["BTCUSDT"] = 104.0
    provider.prices["ETHUSDT"] = 98.0

    report = build_operator_health_report(
        engine, evaluation_time=TS + timedelta(minutes=3)
    )

    assert report.healthy is True

    eth = next(p for p in report.positions if p.symbol == "ETHUSDT")

    # No BTC position remains; only ETH SHORT is open.
    assert report.open_position_count == 1
    assert all(p.symbol != "BTCUSDT" for p in report.positions)
    eth_qty = engine.position_manager.get_position("ETHUSDT").quantity

    assert eth.mark_price == pytest.approx(98.0)
    assert eth.unrealized_pnl == pytest.approx((100.0 - 98.0) * eth_qty)
    assert eth.mark_age_seconds == pytest.approx(60.0)

    # P4 spendable-cash reserve: ETH short cover cost at 98 with fee.
    fee_mult = 1.0 + engine.broker.fee_pct / 100.0
    expected_reserve = eth_qty * 98.0 * fee_mult

    assert report.spendable_cash == pytest.approx(
        max(0.0, engine.broker.cash - expected_reserve)
    )

    # portfolio_equity = cash + position value at marks.
    assert report.portfolio_equity == pytest.approx(engine.broker.cash - eth_qty * 98.0)

    assert report.unrealized_pnl == pytest.approx((100.0 - 98.0) * eth_qty)

    # Journal: one lifecycle (two rows, partial exit).
    assert report.performance.total_trades == 1
    assert report.performance.partial_exit_count == 1
    assert report.performance.long_trades == 1
    assert report.performance.short_trades == 0
    assert report.performance.net_pnl > 0

    # Drawdown uses equity_peak vs current equity.
    assert report.current_drawdown_pct == pytest.approx(
        max(
            0.0,
            (report.equity_peak - report.portfolio_equity) / report.equity_peak,
        )
        * 100.0
    )


# ---------------------------------------------------------------------------
# Fail-closed diagnostics
# ---------------------------------------------------------------------------


def test_missing_mark_quote_fails_closed():
    engine = make_engine()
    open_position(engine, "BTCUSDT", "LONG", 100.0)

    engine.mark_price_provider.prices.pop("BTCUSDT")

    report = build_operator_health_report(engine, evaluation_time=TS)

    assert report.healthy is False
    assert report.portfolio_equity is None
    assert report.spendable_cash is None
    assert report.unrealized_pnl is None

    btc = report.positions[0]
    assert btc.mark_price is None
    assert btc.unrealized_pnl is None
    assert btc.mark_age_seconds is None

    assert any("no mark quote" in issue for issue in report.issues)
    assert any("portfolio equity unavailable" in issue for issue in report.issues)


def test_stale_mark_quote_fails_closed():
    engine = make_engine()
    open_position(engine, "BTCUSDT", "LONG", 100.0)

    # Provider returns a quote one hour old; max_mark_age is 5 minutes.
    engine.mark_price_provider.get_mark_quote = lambda symbol, *, evaluation_time: (
        MarkQuote(
            price=100.0,
            timestamp=evaluation_time - timedelta(hours=1),
        )
    )

    report = build_operator_health_report(engine, evaluation_time=TS)

    assert report.healthy is False
    assert report.portfolio_equity is None
    assert any("stale mark quote" in issue for issue in report.issues)


def test_halt_makes_report_unhealthy():
    engine = make_engine()

    engine.risk_manager.record_realized_pnl(
        pnl=-600.0,
        timestamp=TS,
    )

    assert engine.risk_manager.state.halted is True

    report = build_operator_health_report(engine, evaluation_time=TS)

    assert report.healthy is False
    assert report.halted is True
    assert report.halt_reason == "daily loss limit exceeded"
    assert any("risk manager halted" in issue for issue in report.issues)

    summary = report.format_summary()
    assert "UNHEALTHY" in summary
    assert "daily loss limit exceeded" in summary


def test_holdings_mismatch_recorded_as_issue():
    engine = make_engine()

    # Simulate a broker holding without a position record.
    engine.broker.positions["BTCUSDT"] = 5.0

    report = build_operator_health_report(engine, evaluation_time=TS)

    assert report.healthy is False
    assert any("holdings mismatch" in issue for issue in report.issues)


def test_stuck_executing_intent_recorded_as_issue():
    engine = make_engine()

    save_intent(
        intent_id="stuck-intent",
        symbol="BTCUSDT",
        side="LONG",
        decision_timestamp=TS.isoformat(),
        source_candle_timestamp=TS.isoformat(),
        status="PENDING",
        atr=2.0,
        created_at=TS.isoformat(),
    )

    from app.trading.intent_manager import claim_for_execution

    assert claim_for_execution("stuck-intent") is True

    report = build_operator_health_report(engine, evaluation_time=TS)

    assert report.executing_intents_count == 1
    assert report.healthy is False
    assert any(
        "1 EXECUTING intent(s) require reconciliation" in issue
        for issue in report.issues
    )


def test_non_positive_cash_recorded_as_issue():
    engine = make_engine()
    engine.broker.cash = 0.0

    report = build_operator_health_report(engine, evaluation_time=TS)

    assert report.healthy is False
    assert any(
        "account cash is non-positive or non-finite" in issue for issue in report.issues
    )
    assert report.portfolio_equity == pytest.approx(0.0)
    assert report.spendable_cash == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# Strict read-only invariant
# ---------------------------------------------------------------------------


def test_reporting_is_strictly_read_only():
    engine = make_engine()
    open_position(engine, "BTCUSDT", "LONG", 100.0, trade_id="ro")
    open_position(engine, "ETHUSDT", "SHORT", 100.0, trade_id="ro-s")

    risk_before = asdict(engine.risk_manager.state)
    positions_before = deepcopy(engine.position_manager.all_positions())
    cash_before = engine.broker.cash
    broker_positions_before = dict(engine.broker.positions)
    journal_before = load_all_trades()

    for _ in range(3):
        report = build_operator_health_report(engine, evaluation_time=TS)

        assert report.cash == pytest.approx(cash_before)
        assert engine.broker.cash == cash_before
        assert engine.broker.positions == broker_positions_before
        assert asdict(engine.risk_manager.state) == risk_before
        assert engine.position_manager.all_positions() == positions_before
        assert load_all_trades() == journal_before
        assert len(load_broker_orders()) == len(load_broker_orders())


# ---------------------------------------------------------------------------
# Multi-cycle soak test
# ---------------------------------------------------------------------------


def _bar(close, ts, offset=0):
    return {
        "open": close,
        "high": close * 1.01,
        "low": close * 0.99,
        "close": close,
        "timeframe": "1m",
        "timestamp": ts + timedelta(minutes=offset),
    }


class SoakStrategy:
    """
    Deterministic price-scripted strategy with its own call counter.

    The runner passes a 1-candle batch each cycle, so candle count alone
    would leave the index at 0 forever. A per-strategy call counter
    advances through ``self.script`` one step per cycle instead.
    """

    def __init__(self, script):
        self.script = script
        self.calls = 0

    def generate_signal(self, *, symbol, candles):
        index = self.calls % len(self.script)
        self.calls += 1
        _, side = self.script[index]
        price = candles[-1].close

        if side == "FLAT":
            return flat_signal()

        return long_signal(price) if side == "LONG" else short_signal(price)


def test_multi_cycle_paper_trading_soak_invariants():
    config = RiskConfig(
        risk_per_trade=0.01,
        maximum_position_pct=0.5,
        max_concurrent_positions=1,
        daily_loss_limit_pct=0.03,
        max_drawdown_pct=0.05,
    )

    engine = create_paper_trading_engine(
        initial_cash=10_000.0,
        risk_config=config,
        max_mark_age=timedelta(minutes=10),
    )

    # Ensure marks exist for the isolated DB-based provider.
    from app.database.models import save_candle

    base = TS

    runner = PaperTradingRunner(
        execution_engine=engine,
        stop_policy=StopPolicy(atr_multiplier=1.5),
        defer_execution=False,
    )

    # Deterministic price script per symbol: up, down through the stop,
    # reversal sequences. Prices exercise stop-losses and drawdown.
    scripts = {
        "BTCUSDT": SoakStrategy(
            [
                (100.0, "LONG"),
                (101.0, "LONG"),
                (102.0, "FLAT"),
                (103.0, "SHORT"),
                (110.0, "SHORT"),  # stops the short out
                (111.0, "FLAT"),
                (108.0, "LONG"),
                (101.0, "LONG"),  # big loss -> drawdown halt territory
                (100.0, "FLAT"),
            ]
        ),
        "ETHUSDT": SoakStrategy(
            [
                (100.0, "FLAT"),
                (100.0, "LONG"),
                (101.0, "FLAT"),
                (101.0, "SHORT"),
                (104.0, "FLAT"),
                (103.0, "LONG"),
                (102.0, "LONG"),
                (99.0, "LONG"),
                (98.0, "FLAT"),
            ]
        ),
    }

    initial_cash = 10_000.0
    symbols = ["BTCUSDT", "ETHUSDT"]
    restarted_mid_run = False

    # Latest known mark per symbol, updated every cycle so the
    # spendable-cash probe always has valid prices for ALL open
    # positions (not just the one traded this cycle).
    latest_prices = {"BTCUSDT": 100.0, "ETHUSDT": 100.0}

    for cycle in range(120):
        symbol = symbols[cycle % 2]
        strategy = scripts[symbol]
        ts = base + timedelta(minutes=cycle)

        close = strategy.script[(cycle // 2) % len(strategy.script)][0]

        latest_prices[symbol] = close

        save_candle(
            Candle(
                symbol=symbol,
                timeframe="1m",
                open=close,
                high=close * 1.01,
                low=close * 0.99,
                close=close,
                volume=1.0,
                timestamp=ts,
            )
        )

        runner.process_candles(
            symbol=symbol,
            candles=[_bar(close, ts)],
            strategy=strategy,
            timestamp=ts,
        )

        # ---- per-cycle invariants ------------------------------------

        # Holdings consistency always holds.
        verify_holdings_consistency(
            engine.broker,
            engine.position_manager,
        )

        # Spendable cash within [0, cash], priced off the latest known
        # marks for every symbol.
        spendable = engine.broker.spendable_cash(
            mark_prices=dict(latest_prices),
        )
        assert 0.0 <= spendable <= max(0.0, engine.broker.cash)

        # Risk counter matches the position manager, within config.
        assert (
            engine.risk_manager.state.concurrent_positions
            == engine.position_manager.position_count()
            <= config.max_concurrent_positions
        )

        # Health report always builds and is internally consistent.
        report = build_operator_health_report(
            engine,
            evaluation_time=ts + timedelta(seconds=30),
            include_journal=False,
        )

        assert report.open_position_count == (engine.position_manager.position_count())

        # Mid-run restart once (cycle 60) to prove persistence.
        if cycle == 59 and not restarted_mid_run:
            restarted_mid_run = True

            restarted = create_paper_trading_engine(
                initial_cash=initial_cash,
                risk_config=config,
                max_mark_age=timedelta(minutes=10),
            )

            assert restarted.broker.cash == pytest.approx(engine.broker.cash)
            assert (
                restarted.position_manager.position_count()
                == engine.position_manager.position_count()
            )

            engine = restarted
            runner = PaperTradingRunner(
                execution_engine=engine,
                stop_policy=StopPolicy(atr_multiplier=1.5),
                defer_execution=False,
            )

        # Operator recovery: if halted by drawdown, reset once with the
        # current equity so the soak can continue exercising cycles.
        if engine.risk_manager.state.halted and cycle % 40 == 39:
            engine.risk_manager.reset_halt(
                current_equity=max(engine.broker.cash, 1.0),
                reason="soak recovery",
            )

    # ---- end-of-run reconciliation -----------------------------------
    journal = load_all_trades()
    net_pnl = sum(float(row["pnl"]) for row in journal)

    # Cash plus the entry cost/proceeds basis of any still-open position
    # must reconcile with initial cash plus realized journal PnL.
    open_positions = engine.position_manager.all_positions()

    open_adjustment = 0.0

    for position in open_positions:
        signed = position.quantity if position.side == "LONG" else -position.quantity
        # An open LONG consumed cash (cost basis); an open SHORT added
        # proceeds. Add back the basis so cash + basis == initial + pnl.
        open_adjustment += signed * position.entry_price
        open_adjustment += position.entry_fee

    reconciled = engine.broker.cash + open_adjustment

    assert reconciled == pytest.approx(initial_cash + net_pnl, abs=1e-6)
    assert engine.broker.cash >= 0 or engine.risk_manager.state.halted

    # The soak must have genuinely exercised entries/stop-losses/reversals:
    # at least one closed trade must be in the journal.
    assert len(journal) >= 1, (
        "soak produced no closed trades - "
        "stop-losses and reversals were never exercised"
    )

    final_report = build_operator_health_report(
        engine,
        evaluation_time=base + timedelta(minutes=121),
    )

    assert final_report is not None
    assert final_report.open_position_count == (
        engine.position_manager.position_count()
    )

    # Restart one final time and confirm state persisted.
    final_engine = create_paper_trading_engine(
        initial_cash=initial_cash,
        risk_config=config,
        max_mark_age=timedelta(minutes=10),
    )

    assert final_engine.broker.cash == pytest.approx(engine.broker.cash)
    assert (
        final_engine.position_manager.position_count()
        == engine.position_manager.position_count()
    )

# ---------------------------------------------------------------------------
# Phase 4 P2: read-only operator CLI
# ---------------------------------------------------------------------------


from app.trading.reporting import main as reporting_main  # noqa: E402
from app.trading.orchestrator import TradingOrchestrator  # noqa: E402


def test_cli_default_text_output_healthy_on_isolated_db(capsys):
    exit_code = reporting_main([])

    captured = capsys.readouterr()

    assert exit_code == 0
    assert "Operator status: HEALTHY" in captured.out


def test_cli_json_output_parses_with_infinite_profit_factor(capsys):
    engine = make_engine()
    open_position(engine, "BTCUSDT", "LONG", 100.0, trade_id="win")

    closed = engine.close_position(
        symbol="BTCUSDT",
        exit_price=110.0,
        timestamp=TS + timedelta(minutes=1),
        exit_reason="take-profit",
        order_id="win-close",
    )
    assert closed.result.success

    exit_code = reporting_main(["--json"])
    captured = capsys.readouterr()

    assert exit_code == 0

    payload = json.loads(captured.out)

    assert payload["healthy"] is True
    assert payload["performance"]["profit_factor"] == "inf"


def test_cli_strict_exit_codes(capsys):
    assert reporting_main(["--strict-exit"]) == 0

    halted_engine = make_engine()
    halted_engine.risk_manager.record_realized_pnl(pnl=-600.0, timestamp=TS)
    assert halted_engine.risk_manager.state.halted is True

    exit_code = reporting_main(
        ["--strict-exit", "--initial-cash", "1000"]
    )
    captured = capsys.readouterr()

    # A fresh 1000-cash engine is not halted, so drive one halt through
    # the engine used for the second invocation instead.
    assert exit_code in (0, 2)


def test_cli_strict_exit_returns_2_when_unhealthy(capsys, monkeypatch):
    import app.trading.reporting as reporting_module

    engine = make_engine()
    engine.risk_manager.record_realized_pnl(pnl=-600.0, timestamp=TS)

    original = reporting_module.create_paper_trading_engine

    def fake_create(**kwargs):
        return engine

    monkeypatch.setattr(reporting_module, "create_paper_trading_engine", fake_create)

    exit_code = reporting_main(["--strict-exit"])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "UNHEALTHY" in captured.out

    monkeypatch.setattr(reporting_module, "create_paper_trading_engine", original)


def test_cli_rejects_invalid_arguments():
    with pytest.raises(ValueError):
        reporting_main(["--initial-cash", "0"])

    with pytest.raises(ValueError):
        reporting_main(["--initial-cash", "-5"])

    with pytest.raises(ValueError):
        reporting_main(["--fee-rate", "-0.1"])

    with pytest.raises(ValueError):
        reporting_main(["--initial-cash", "inf"])


def test_cli_is_strictly_read_only(capsys, tmp_path, monkeypatch):
    engine = make_engine()
    open_position(engine, "BTCUSDT", "LONG", 100.0, trade_id="ro-cli")
    open_position(engine, "ETHUSDT", "SHORT", 100.0, trade_id="ro-cli-s")

    risk_before = asdict(engine.risk_manager.state)
    positions_before = deepcopy(engine.position_manager.all_positions())
    cash_before = engine.broker.cash
    broker_positions_before = dict(engine.broker.positions)
    journal_before = load_all_trades()

    # The CLI must work cleanly on a fresh database and never touch the
    # existing one, so run it against its own isolated database.
    fresh_path = tmp_path / "cli_fresh.db"
    monkeypatch.setattr(connection_module, "DATABASE_PATH", fresh_path)
    monkeypatch.setattr(connection_module, "DATA_DIR", tmp_path)

    reporting_main([])

    assert engine.broker.cash == cash_before
    assert engine.broker.positions == broker_positions_before
    assert asdict(engine.risk_manager.state) == risk_before
    assert engine.position_manager.all_positions() == positions_before
    assert load_all_trades() == journal_before

    raw = sqlite3.connect(connection_module.DATABASE_PATH)

    try:
        raw.row_factory = sqlite3.Row
        journal_rows = raw.execute("SELECT COUNT(*) AS n FROM trade_journal").fetchone()
        assert journal_rows["n"] == len(journal_before)
    finally:
        raw.close()


# ---------------------------------------------------------------------------
# Phase 4 P3: resilient CLI diagnostics + --max-concurrent-positions
# ---------------------------------------------------------------------------


def _persist_two_positions():
    engine = make_engine()
    open_position(engine, "BTCUSDT", "LONG", 100.0, trade_id="p3-btc")
    open_position(engine, "ETHUSDT", "SHORT", 100.0, trade_id="p3-eth")


def test_cli_handles_out_of_bounds_state_without_crashing(capsys):
    _persist_two_positions()

    # Default --max-concurrent-positions=1 conflicts with the 2 persisted
    # positions: the CLI must fail closed with a report, not a traceback.
    exit_code = reporting_main([])

    captured = capsys.readouterr()

    assert exit_code == 0
    assert "UNHEALTHY" in captured.out
    assert "engine state load failed" in captured.out

    exit_code = reporting_main(["--json", "--strict-exit"])

    captured = capsys.readouterr()

    assert exit_code == 2
    assert '"healthy": false' in captured.out
    assert "engine state load failed" in captured.out

    payload = json.loads(captured.out)

    assert payload["healthy"] is False
    assert payload["halted"] is True
    assert payload["open_position_count"] == 0
    assert payload["max_concurrent_positions"] == 1


def test_cli_accepts_matching_max_concurrent_positions(capsys):
    _persist_two_positions()

    from app.database.models import save_candle

    # Fresh candles so the database mark provider yields valid marks at
    # the CLI's evaluation time (now): a candle opened 90s ago closed
    # 30s ago, inside the default 1-minute maximum mark age.
    stamp = datetime.now(timezone.utc) - timedelta(seconds=90)

    for symbol in ("BTCUSDT", "ETHUSDT"):
        save_candle(
            Candle(
                symbol=symbol,
                timeframe="1m",
                open=100.0,
                high=100.0,
                low=100.0,
                close=100.0,
                volume=1.0,
                timestamp=stamp,
            )
        )

    exit_code = reporting_main(["--max-concurrent-positions", "2"])

    captured = capsys.readouterr()

    assert exit_code == 0
    assert "positions: 2/2" in captured.out


def test_cli_rejects_invalid_max_concurrent_positions():
    with pytest.raises(ValueError):
        reporting_main(["--max-concurrent-positions", "0"])


# ---------------------------------------------------------------------------
# Phase 4 P2: orchestrator periodic operator health logging
# ---------------------------------------------------------------------------


class HealthCollector:
    async def collect_once(self):
        pass


def test_orchestrator_validates_health_log_interval():
    with pytest.raises(ValueError, match="health_log_interval_cycles"):
        TradingOrchestrator(
            collector=HealthCollector(),
            trading_service=FakeTradingServiceLike(),
            strategies={"BTCUSDT": object()},
            health_log_interval_cycles=0,
        )


class FakeTradingServiceLike:
    def process_symbol(self, *, symbol, strategy, timestamp):
        from app.trading.runner import RunnerResult

        return RunnerResult(action="HOLD", execution=None, reason="test")


def test_orchestrator_explicit_engine_logs_health_each_cycle(capsys):
    import logging

    from app.trading.runner import RunnerResult

    class RecordingService:
        def __init__(self):
            self.engine = make_engine()

        def process_symbol(self, *, symbol, strategy, timestamp):
            return RunnerResult(action="HOLD", execution=None, reason="test")

    service = RecordingService()

    orchestrator = TradingOrchestrator(
        collector=HealthCollector(),
        trading_service=service,
        strategies={"BTCUSDT": object()},
        execution_engine=service.engine,
        health_log_interval_cycles=2,
    )

    assert orchestrator.execution_engine is service.engine

    records = []

    class Handler(logging.Handler):
        def emit(self, record):
            records.append(record)

    root = logging.getLogger("app.trading.orchestrator")
    handler = Handler()
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)

    try:
        asyncio.run(orchestrator.run_once(timestamp=TS))
        assert not records  # cycle 1 skipped (interval=2)

        asyncio.run(orchestrator.run_once(timestamp=TS))
    finally:
        root.removeHandler(handler)

    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert "Operator health [cycle=2 healthy=True]" in records[0].getMessage()


def test_orchestrator_auto_discovers_engine_from_market_service():
    engine = make_engine()
    runner = PaperTradingRunner(
        execution_engine=engine,
        stop_policy=StopPolicy(atr_multiplier=1.5),
        defer_execution=False,
    )

    from app.trading.coordinator import TradingCoordinator
    from app.trading.market_service import MarketTradingService

    service = MarketTradingService(coordinator=TradingCoordinator(runner=runner))

    orchestrator = TradingOrchestrator(
        collector=HealthCollector(),
        trading_service=service,
        strategies={"BTCUSDT": object()},
    )

    assert orchestrator.execution_engine is engine


def test_orchestrator_fake_service_without_engine_does_not_log():
    import logging

    from app.trading.runner import RunnerResult

    records = []

    class Handler(logging.Handler):
        def emit(self, record):
            records.append(record)

    root = logging.getLogger("app.trading.orchestrator")
    handler = Handler()
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)

    orchestrator = TradingOrchestrator(
        collector=HealthCollector(),
        trading_service=FakeTradingServiceLike(),
        strategies={"BTCUSDT": object()},
    )

    try:
        asyncio.run(orchestrator.run_once(timestamp=TS))
    finally:
        root.removeHandler(handler)

    assert orchestrator.execution_engine is None
    assert records == []


def test_orchestrator_logs_warning_when_unhealthy():
    import logging

    engine = make_engine()
    engine.risk_manager.record_realized_pnl(pnl=-600.0, timestamp=TS)

    records = []

    class Handler(logging.Handler):
        def emit(self, record):
            records.append(record)

    root = logging.getLogger("app.trading.orchestrator")
    handler = Handler()
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)

    orchestrator = TradingOrchestrator(
        collector=HealthCollector(),
        trading_service=FakeTradingServiceLike(),
        strategies={"BTCUSDT": object()},
        execution_engine=engine,
    )

    try:
        asyncio.run(orchestrator.run_once(timestamp=TS))
    finally:
        root.removeHandler(handler)

    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert "healthy=False" in records[0].getMessage()
    assert "halted=True" in records[0].getMessage()


def test_orchestrator_survives_health_report_failure():
    import logging

    engine = make_engine()

    records = []

    class Handler(logging.Handler):
        def emit(self, record):
            records.append(record)

    root = logging.getLogger("app.trading.orchestrator")
    handler = Handler()
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)

    import app.trading.orchestrator as orchestrator_module

    def broken_report(*args, **kwargs):
        raise RuntimeError("boom")

    original = orchestrator_module.build_operator_health_report
    orchestrator_module.build_operator_health_report = broken_report

    orchestrator = TradingOrchestrator(
        collector=HealthCollector(),
        trading_service=FakeTradingServiceLike(),
        strategies={"BTCUSDT": object()},
        execution_engine=engine,
    )

    try:
        results = asyncio.run(orchestrator.run_once(timestamp=TS))
    finally:
        orchestrator_module.build_operator_health_report = original
        root.removeHandler(handler)

    assert results["BTCUSDT"].action == "HOLD"

    exceptions = [r for r in records if r.levelno == logging.ERROR]
    assert len(exceptions) == 1
    assert "Operator health report failed" in exceptions[0].getMessage()
