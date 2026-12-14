"""
Cross-Stage Integration Tests: Full multi-symbol reconciliation cycle (Windows A-E)
with RiskManager equity verification.
"""

from datetime import datetime, timedelta, timezone

import pytest

from app.database.models import initialize_paper_broker_database
from app.risk.manager import RiskManager
from app.risk.models import RiskConfig
from app.trading import intent_manager
from app.trading.broker import PaperBroker
from app.trading.journal import initialize_trade_journal, save_trade
from app.trading.position_manager import PositionManager
from app.trading.reconciliation import ReconciliationError, reconcile_trading_state


T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
T1 = T0 + timedelta(hours=1)
T2 = T0 + timedelta(hours=2)


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_full_reconciliation_cycle.db"
    monkeypatch.setattr("app.database.connection.DB_PATH", db_file, raising=False)
    monkeypatch.setattr("app.database.models.DB_PATH", db_file, raising=False)
    initialize_paper_broker_database()
    initialize_trade_journal()
    intent_manager.initialize_intent_db()


def _seed_healthy_eth_position(broker: PaperBroker, pm: PositionManager):
    """Open a consistent, already-executed ETHUSDT position in the portfolio."""
    intent_manager.create_intent(
        symbol="ETHUSDT",
        side="LONG",
        decision_timestamp=T0,
        source_candle_timestamp=T0,
        atr=10.0,
        reason="strategy_signal",
        intent_id="eth-open-1",
    )
    assert intent_manager.claim_for_execution("eth-open-1") is True
    res = broker.execute_market_order(
        symbol="ETHUSDT",
        side="BUY",
        quantity=2.0,
        price=2000.0,
        timestamp=T0,
        order_id="eth-open-1:open",
    )
    assert res.success is True
    pm.open_position(result=res, stop_price=1900.0, trade_id="eth-open-1")
    intent_manager.update_status(
        intent_id="eth-open-1",
        status="EXECUTED",
        executed_at=T0,
        trade_id="eth-open-1",
        reason="executed",
    )


def _make_risk_manager(initial_equity: float = 10_000.0) -> RiskManager:
    return RiskManager(
        initial_equity=initial_equity,
        config=RiskConfig(
            risk_per_trade=0.01,
            maximum_position_pct=0.50,
            minimum_position_size=0.0,
            max_concurrent_positions=3,
            daily_loss_limit_pct=0.10,
            max_drawdown_pct=0.20,
        ),
    )


def _portfolio_equity(broker: PaperBroker, marks: dict[str, float]) -> float:
    return broker.cash + sum(
        qty * marks[sym] for sym, qty in broker.positions.items()
    )


def test_multi_symbol_window_a_and_d_reconcile_and_preserve_risk_equity():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    pm = PositionManager()
    _seed_healthy_eth_position(broker, pm)

    # Window A on BTCUSDT: claimed, no broker order -> RELEASED back to PENDING
    intent_a = intent_manager.create_intent(
        symbol="BTCUSDT",
        side="LONG",
        decision_timestamp=T1,
        source_candle_timestamp=T1,
        atr=5.0,
        reason="strategy_signal",
        intent_id="btc-win-a",
    )
    assert intent_manager.claim_for_execution(intent_a.intent_id) is True

    report_a = reconcile_trading_state(broker=broker, position_manager=pm)
    assert len(report_a.actions) == 1
    assert report_a.actions[0].outcome == "RELEASED"
    assert intent_manager.get_intent("btc-win-a").status == "PENDING"

    # Window D on BTCUSDT: claimed, open FILLED, position saved -> EXECUTED
    assert intent_manager.claim_for_execution("btc-win-a") is True
    btc_open = broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=1.0,
        price=1000.0,
        timestamp=T2,
        order_id="btc-win-a:open",
    )
    assert btc_open.success is True
    pm.open_position(result=btc_open, stop_price=950.0, trade_id="btc-win-a")

    report_d = reconcile_trading_state(broker=broker, position_manager=pm)
    assert len(report_d.actions) == 1
    assert report_d.actions[0].outcome == "EXECUTED"
    assert intent_manager.get_intent("btc-win-a").status == "EXECUTED"

    # Multi-symbol portfolio equity feeds RiskManager cleanly
    eq = _portfolio_equity(broker, {"ETHUSDT": 2100.0, "BTCUSDT": 1050.0})
    assert eq > 10_000.0
    rm = _make_risk_manager(initial_equity=10_000.0)
    decision = rm.evaluate_trade(
        equity=eq,
        entry_price=500.0,
        stop_price=480.0,
        timestamp=T2,
        cash_available=broker.cash,
    )
    assert decision.allowed is True
    assert decision.quantity > 0.0


def test_multi_symbol_window_b_reversal_close_preserves_other_symbol():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    pm = PositionManager()
    _seed_healthy_eth_position(broker, pm)

    # Prior BTC position closed by reversal close order, then crash before new open
    prior_open = broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=1.0,
        price=1000.0,
        timestamp=T0,
        order_id="btc-prior:open",
    )
    assert prior_open.success is True
    intent_manager.create_intent(
        symbol="BTCUSDT",
        side="LONG",
        decision_timestamp=T0,
        source_candle_timestamp=T0,
        atr=5.0,
        reason="strategy_signal",
        intent_id="btc-prior",
    )
    assert intent_manager.claim_for_execution("btc-prior") is True
    intent_manager.update_status(
        intent_id="btc-prior",
        status="EXECUTED",
        executed_at=T0,
        trade_id="btc-prior",
        reason="prior open",
    )

    rev_intent = intent_manager.create_intent(
        symbol="BTCUSDT",
        side="SHORT",
        decision_timestamp=T1,
        source_candle_timestamp=T1,
        atr=5.0,
        reason="strategy_signal",
        intent_id="btc-win-b",
    )
    assert intent_manager.claim_for_execution(rev_intent.intent_id) is True

    close_res = broker.execute_market_order(
        symbol="BTCUSDT",
        side="SELL",
        quantity=1.0,
        price=1050.0,
        timestamp=T1,
        order_id="btc-win-b:close",
    )
    assert close_res.success is True
    save_trade(
        trade_id="btc-prior",
        symbol="BTCUSDT",
        side="LONG",
        quantity=1.0,
        entry_price=1000.0,
        exit_price=1050.0,
        pnl=47.95,
        fee=2.05,
        entry_time=T0,
        exit_time=T1,
        exit_reason="strategy reversal",
    )

    report = reconcile_trading_state(broker=broker, position_manager=pm)
    assert len(report.actions) == 1
    assert report.actions[0].outcome == "FAILED"
    assert intent_manager.get_intent("btc-win-b").closed_trade_id == "btc-prior"
    assert pm.get_position("ETHUSDT") is not None


@pytest.mark.parametrize("window", ["C", "E"])
def test_multi_symbol_ambiguous_windows_c_and_e_abort_startup(window):
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    pm = PositionManager()
    _seed_healthy_eth_position(broker, pm)

    iid = f"btc-win-{window.lower()}"
    intent_manager.create_intent(
        symbol="BTCUSDT",
        side="LONG",
        decision_timestamp=T1,
        source_candle_timestamp=T1,
        atr=5.0,
        reason="strategy_signal",
        intent_id=iid,
    )
    assert intent_manager.claim_for_execution(iid) is True

    open_res = broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=1.0,
        price=1000.0,
        timestamp=T1,
        order_id=f"{iid}:open",
    )
    assert open_res.success is True

    if window == "E":
        stop_res = broker.execute_market_order(
            symbol="BTCUSDT",
            side="SELL",
            quantity=1.0,
            price=950.0,
            timestamp=T1,
            order_id=f"{iid}:stop",
        )
        assert stop_res.success is True

    with pytest.raises(ReconciliationError):
        reconcile_trading_state(broker=broker, position_manager=pm)

    assert intent_manager.get_intent(iid).status == "EXECUTING"
