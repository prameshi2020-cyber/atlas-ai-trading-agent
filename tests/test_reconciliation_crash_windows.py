"""
Stage 5: Reconciliation crash-window verification tests (Windows A-E).
"""

from datetime import datetime, timedelta, timezone

import pytest

from app.database.models import initialize_paper_broker_database
from app.trading import intent_manager
from app.trading.broker import PaperBroker
from app.trading.journal import initialize_trade_journal, save_trade
from app.trading.position_manager import PositionManager
from app.trading.reconciliation import ReconciliationError, reconcile_trading_state


T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
T1 = T0 + timedelta(hours=1)


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_stage5_atlas.db"
    monkeypatch.setattr("app.database.connection.DB_PATH", db_file, raising=False)
    monkeypatch.setattr("app.database.models.DB_PATH", db_file, raising=False)
    initialize_paper_broker_database()
    initialize_trade_journal()
    intent_manager.initialize_intent_db()


def _create_executing_intent(intent_id: str, side: str = "LONG"):
    intent = intent_manager.create_intent(
        symbol="BTCUSDT",
        side=side,
        decision_timestamp=T0,
        source_candle_timestamp=T0,
        atr=1.0,
        reason="strategy_signal",
        intent_id=intent_id,
    )
    assert intent_manager.claim_for_execution(intent.intent_id) is True
    return intent


def test_window_a_claim_before_broker_call_releases_to_pending():
    intent = _create_executing_intent("win-a")
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    pm = PositionManager()

    report = reconcile_trading_state(broker=broker, position_manager=pm)

    assert len(report.actions) == 1
    assert report.actions[0].intent_id == intent.intent_id
    assert report.actions[0].outcome == "RELEASED"
    assert intent_manager.get_intent(intent.intent_id).status == "PENDING"

    # Idempotency: second run makes no further changes
    report2 = reconcile_trading_state(broker=broker, position_manager=pm)
    assert report2.changed is False


def test_window_b_reversal_close_filled_before_open_marks_failed_with_closed_trade_id():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    pm = PositionManager()

    # Simulate prior position opened and then closed by reversal close order
    prior_open = broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=1.0,
        price=100.0,
        timestamp=T0,
        order_id="prior-trade:open",
    )
    assert prior_open.success is True
    intent_manager.create_intent(
        symbol="BTCUSDT",
        side="LONG",
        decision_timestamp=T0 - timedelta(hours=1),
        source_candle_timestamp=T0 - timedelta(hours=1),
        atr=1.0,
        reason="strategy_signal",
        intent_id="prior-trade",
    )
    assert intent_manager.claim_for_execution("prior-trade") is True
    intent_manager.update_status(
        intent_id="prior-trade",
        status="EXECUTED",
        executed_at=T0,
        trade_id="prior-trade",
        reason="prior open",
    )

    intent = _create_executing_intent("win-b", side="SHORT")

    close_res = broker.execute_market_order(
        symbol="BTCUSDT",
        side="SELL",
        quantity=1.0,
        price=110.0,
        timestamp=T1,
        order_id=f"{intent.intent_id}:close",
    )
    assert close_res.success is True

    save_trade(
        trade_id="prior-trade",
        symbol="BTCUSDT",
        side="LONG",
        quantity=1.0,
        entry_price=100.0,
        exit_price=110.0,
        pnl=9.79,
        fee=0.21,
        entry_time=T0,
        exit_time=T1,
        exit_reason="strategy reversal",
    )

    report = reconcile_trading_state(broker=broker, position_manager=pm)

    assert len(report.actions) == 1
    assert report.actions[0].intent_id == intent.intent_id
    assert report.actions[0].outcome == "FAILED"

    reloaded = intent_manager.get_intent(intent.intent_id)
    assert reloaded.status == "FAILED"
    assert reloaded.closed_trade_id == "prior-trade"


def test_window_c_open_filled_before_position_saved_raises_reconciliation_error():
    intent = _create_executing_intent("win-c")
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    pm = PositionManager()

    open_res = broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=1.0,
        price=100.0,
        timestamp=T1,
        order_id=f"{intent.intent_id}:open",
    )
    assert open_res.success is True

    with pytest.raises(ReconciliationError):
        reconcile_trading_state(broker=broker, position_manager=pm)

    assert intent_manager.get_intent(intent.intent_id).status == "EXECUTING"


def test_window_d_open_filled_and_position_saved_reconciles_to_executed():
    intent = _create_executing_intent("win-d")
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    pm = PositionManager()

    open_res = broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=1.0,
        price=100.0,
        timestamp=T1,
        order_id=f"{intent.intent_id}:open",
    )
    assert open_res.success is True

    pm.open_position(
        result=open_res,
        stop_price=98.5,
        trade_id=intent.intent_id,
    )

    report = reconcile_trading_state(broker=broker, position_manager=pm)

    assert len(report.actions) == 1
    assert report.actions[0].intent_id == intent.intent_id
    assert report.actions[0].outcome == "EXECUTED"

    reloaded = intent_manager.get_intent(intent.intent_id)
    assert reloaded.status == "EXECUTED"
    assert reloaded.trade_id == intent.intent_id


def test_window_e_entry_bar_stop_filled_without_journal_raises_reconciliation_error():
    intent = _create_executing_intent("win-e")
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001)
    pm = PositionManager()

    open_res = broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=1.0,
        price=100.0,
        timestamp=T1,
        order_id=f"{intent.intent_id}:open",
    )
    assert open_res.success is True

    stop_res = broker.execute_market_order(
        symbol="BTCUSDT",
        side="SELL",
        quantity=1.0,
        price=98.5,
        timestamp=T1,
        order_id=f"{intent.intent_id}:stop",
    )
    assert stop_res.success is True

    with pytest.raises(ReconciliationError):
        reconcile_trading_state(broker=broker, position_manager=pm)

    assert intent_manager.get_intent(intent.intent_id).status == "EXECUTING"
