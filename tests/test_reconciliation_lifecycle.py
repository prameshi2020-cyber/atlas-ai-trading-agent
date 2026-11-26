"""
Trade-lifecycle reconciliation: open-order verification and stop-order crash
recovery.

Two guarantees are tested here.

1. When an open order is confirmed, the position record and the journal must
   tell ONE consistent story. A trade is OPEN (position record, no journal
   row) or CLOSED (no position record, exactly one agreeing journal row).
   Every other combination fails closed.

2. Every deterministic stop order (`<intent>:stop` for the execution candle,
   `stop:<trade>` for later candles) is reconciled against its position and
   journal lifecycle, INCLUDING after the intent has already become
   EXECUTED. The journal row is written last, so each crash window leaves a
   different partial state:

       window                              broker  position  journal
       ----------------------------------  ------  --------  -------
       before the stop order               open    open      none
       after broker, before position       flat    OPEN      none   -> abort
       after position, before journal      flat    closed    NONE   -> abort
       after journal (complete)            flat    closed    row

Crashes are BaseException subclasses, which the engine's in-process rollback
(`except Exception`) does not catch, so the databases are left exactly as a
killed process would leave them.
"""

import sqlite3
from datetime import datetime

import pytest

from app.database import connection as connection_module
from app.database.models import load_broker_order, load_broker_orders
from app.trading import intent_manager
from app.trading.journal import save_trade
from app.trading.reconciliation import ReconciliationError

from tests.test_deferred_execution import (
    Sides,
    at,
    bar,
    get_position,
    intents,
    journal_rows,
    make_runner,
    order_ids,
    step,
)
from tests.test_reconciliation import Crash, crash_patch, reconcile, restart  # noqa: F401


# A breach on the ENTRY candle (bar 1): the intent executes and is stopped
# out in the same call (stop order id "<intent>:stop").
ENTRY_BARS = [
    bar(0, 100.0, 101.0, 99.0, 100.0),
    bar(1, 100.0, 101.0, 97.0, 98.0),
]

# A breach on a LATER candle (bar 2): found by the stop scan (stop order id
# "stop:<trade>").
SCAN_BARS = [
    bar(0, 100.0, 101.0, 99.0, 100.0),
    bar(1, 100.0, 101.0, 99.5, 100.0),
    bar(2, 99.0, 99.5, 97.0, 98.0),
]


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def raw():
    connection = sqlite3.connect(connection_module.DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def force_intent_status(intent_id, status):
    connection = raw()
    connection.execute(
        "UPDATE pending_intents SET status = ? WHERE intent_id = ?",
        (status, intent_id),
    )
    connection.commit()
    connection.close()


def sql(statement, params=()):
    connection = raw()
    connection.execute(statement, params)
    connection.commit()
    connection.close()


def open_trade():
    """One intent executed and still open. Returns (runner, trade_id)."""
    runner = make_runner()
    strategy = Sides("LONG", "FLAT")

    step(runner, strategy, 0)
    step(runner, strategy, 1)

    assert get_position(runner) is not None

    return runner, intents()[0].intent_id


def stopped_trade():
    """One intent executed and stopped out on the entry candle (complete)."""
    runner = make_runner()
    strategy = Sides("LONG", "FLAT", atr=1.0)

    step(runner, strategy, 0, ENTRY_BARS)
    step(runner, strategy, 1, ENTRY_BARS)

    assert get_position(runner) is None
    assert len(journal_rows()) == 1

    return runner, intents()[0].intent_id


def scan_stopped_trade():
    """One intent executed, then stopped out on a later candle (complete)."""
    runner = make_runner()
    strategy = Sides("LONG", "FLAT", "FLAT", atr=1.0)

    for upto in range(3):
        step(runner, strategy, upto, SCAN_BARS)

    assert get_position(runner) is None
    assert len(journal_rows()) == 1

    return runner, intents()[0].intent_id


# (factory, id of the stop order the trade carries)
STOPPED_TRADES = {
    "entry_bar": (stopped_trade, "{tid}:stop"),
    "scan": (scan_stopped_trade, "stop:{tid}"),
}


# ---------------------------------------------------------------------------
# 1. Open-order verification: both records must tell one story
# ---------------------------------------------------------------------------


def test_healthy_open_and_closed_trades_reconcile_without_actions():
    runner = make_runner()
    strategy = Sides("LONG", "SHORT", "FLAT")

    step(runner, strategy, 0)
    step(runner, strategy, 1)  # LONG open, SHORT intent persisted
    step(runner, strategy, 2)  # reversal: first trade closed, SHORT open

    assert len(journal_rows()) == 1

    restarted = restart()

    assert reconcile(restarted).actions == []


@pytest.mark.parametrize("intent_status", ["EXECUTING", "EXECUTED"])
def test_open_position_plus_journal_row_is_a_contradiction(intent_status):
    """
    The open order is confirmed and the position is still open, but a journal
    row also exists for the same trade. The old check only looked for BOTH
    being absent, so it accepted this.
    """
    runner, trade_id = open_trade()
    position = get_position(runner)

    save_trade(
        trade_id=trade_id,
        symbol=position.symbol,
        side=position.side,
        quantity=position.quantity,
        entry_price=position.entry_price,
        exit_price=99.0,
        entry_time=position.entry_time,
        exit_time=at(2),
        pnl=-1.0,
        fee=0.1,
        exit_reason="manual",
    )

    force_intent_status(trade_id, intent_status)

    restarted = restart()

    with pytest.raises(ReconciliationError, match="still open AND a journal row"):
        reconcile(restarted)

    assert intent_manager.get_intent(trade_id).status == intent_status


@pytest.mark.parametrize("intent_status", ["EXECUTING", "EXECUTED"])
def test_closed_trade_with_no_journal_row_is_incomplete(intent_status):
    runner, trade_id = stopped_trade()

    sql("DELETE FROM trade_journal WHERE trade_id = ?", (trade_id,))
    force_intent_status(trade_id, intent_status)

    restarted = restart()

    with pytest.raises(ReconciliationError, match="journal row"):
        reconcile(restarted)


def test_reversal_closed_trade_with_no_journal_row_is_incomplete():
    """Closed by the NEXT intent's reversal; no stop order is involved."""
    runner = make_runner()
    strategy = Sides("LONG", "SHORT", "FLAT")

    step(runner, strategy, 0)
    step(runner, strategy, 1)
    step(runner, strategy, 2)

    first = intents()[0].intent_id

    sql("DELETE FROM trade_journal WHERE trade_id = ?", (first,))

    restarted = restart()

    with pytest.raises(ReconciliationError, match="neither a position record nor a journal row"):
        reconcile(restarted)


def test_journal_row_that_disagrees_with_the_open_order_fails_closed():
    runner, trade_id = stopped_trade()

    sql(
        "UPDATE trade_journal SET entry_price = entry_price + 5 WHERE trade_id = ?",
        (trade_id,),
    )

    restarted = restart()

    with pytest.raises(ReconciliationError, match="entry price"):
        reconcile(restarted)


def test_failed_verification_leaves_an_executing_intent_untouched():
    """
    "Changes nothing for that trade": the lifecycle is verified BEFORE the
    intent is moved to EXECUTED, so an unsafe trade stays EXECUTING for a
    human instead of being half-resolved.
    """
    runner, trade_id = stopped_trade()

    sql(
        "UPDATE trade_journal SET entry_price = entry_price + 5 WHERE trade_id = ?",
        (trade_id,),
    )
    force_intent_status(trade_id, "EXECUTING")

    restarted = restart()

    with pytest.raises(ReconciliationError, match="entry price"):
        reconcile(restarted)

    stored = intent_manager.get_intent(trade_id)

    assert stored.status == "EXECUTING"
    assert stored.executed_at is None or stored.reason != (
        "reconciled after restart: execution completed"
    )


def test_duplicate_journal_rows_for_one_trade_fail_closed():
    runner, trade_id = stopped_trade()
    row = journal_rows()[0]

    save_trade(
        trade_id=trade_id,
        symbol=row["symbol"],
        side=row["side"],
        quantity=row["quantity"],
        entry_price=row["entry_price"],
        exit_price=row["exit_price"],
        entry_time=datetime.fromisoformat(row["entry_time"]),
        exit_time=datetime.fromisoformat(row["exit_time"]),
        pnl=row["pnl"],
        fee=row["fee"],
        exit_reason=row["exit_reason"],
    )

    restarted = restart()

    with pytest.raises(ReconciliationError, match="2 journal rows"):
        reconcile(restarted)


def test_position_record_that_disagrees_with_the_open_order_fails_closed():
    runner, trade_id = open_trade()

    # Keep broker holdings and the record consistent with each other so that
    # only the open-order verification can notice the corruption.
    sql(
        "UPDATE positions SET entry_price = entry_price + 7 WHERE trade_id = ?",
        (trade_id,),
    )

    restarted = restart()

    with pytest.raises(ReconciliationError, match=f"{trade_id}:open on entry price"):
        reconcile(restarted)


def test_executing_intent_whose_trade_is_already_closed_and_journaled_is_marked_executed():
    runner, trade_id = stopped_trade()

    force_intent_status(trade_id, "EXECUTING")

    restarted = restart()
    report = reconcile(restarted)

    assert [a.outcome for a in report.actions] == ["EXECUTED"]
    assert intent_manager.get_intent(trade_id).status == "EXECUTED"
    assert len(journal_rows()) == 1


@pytest.mark.parametrize("status", ["PENDING", "EXPIRED", "CANCELLED", "FAILED"])
def test_applied_open_order_for_an_intent_that_is_not_executed_fails_closed(status):
    runner, trade_id = open_trade()

    force_intent_status(trade_id, status)

    restarted = restart()

    with pytest.raises(ReconciliationError, match=f"is {status} but its open order"):
        reconcile(restarted)


# ---------------------------------------------------------------------------
# 2. Stop-order crash windows, after the intent is already EXECUTED
# ---------------------------------------------------------------------------

PATHS = {
    # (bars, calls before the crashing call, crashing call index, stop id fmt)
    "entry_bar": (ENTRY_BARS, 0, 1, "{tid}:stop"),
    "scan": (SCAN_BARS, 1, 2, "stop:{tid}"),
}


def _is_stop_order(order_id):
    return order_id is not None and (
        order_id.endswith(":stop") or order_id.startswith("stop:")
    )


def inject(window, runner, crash_patch):
    engine = runner.execution_engine

    if window == "before_broker":
        real = engine.broker.execute_market_order

        def maybe_die(**kwargs):
            if _is_stop_order(kwargs.get("order_id")):
                raise Crash()

            return real(**kwargs)

        crash_patch.setattr(engine.broker, "execute_market_order", maybe_die)

    elif window == "after_broker_before_position":
        def die(**kwargs):
            raise Crash()

        crash_patch.setattr(engine.position_manager, "close_position", die)

    elif window == "after_position_before_journal":
        def die(**kwargs):
            raise Crash()

        crash_patch.setattr("app.trading.execution.save_trade", die)

    elif window == "after_journal":
        real_close = engine.close_position

        def close_then_die(**kwargs):
            real_close(**kwargs)
            raise Crash()

        crash_patch.setattr(engine, "close_position", close_then_die)

    else:  # pragma: no cover
        raise AssertionError(window)


def drive_to_crash(path, window, crash_patch):
    bars, preliminary_calls, crash_call, stop_fmt = PATHS[path]
    runner = make_runner()
    strategy = Sides("LONG", "FLAT", "FLAT", atr=1.0)

    for upto in range(preliminary_calls + 1):
        step(runner, strategy, upto, bars)

    if path == "scan":
        # Executed on bar 1, still open before the breaching bar 2.
        assert get_position(runner) is not None

    trade_id = intents()[0].intent_id

    inject(window, runner, crash_patch)

    with pytest.raises(Crash):
        step(runner, strategy, crash_call, bars)

    # The intent became EXECUTED BEFORE the stop was processed.
    assert intent_manager.get_intent(trade_id).status == "EXECUTED"

    return runner, trade_id, stop_fmt.format(tid=trade_id), bars, crash_call


@pytest.mark.parametrize("path", ["entry_bar", "scan"])
def test_crash_before_the_stop_order_leaves_a_clean_open_trade(
    path, crash_patch
):
    runner, trade_id, stop_id, bars, crash_call = drive_to_crash(
        path, "before_broker", crash_patch
    )

    assert order_ids() == [f"{trade_id}:open"]

    crash_patch.undo()
    restarted = restart()

    assert reconcile(restarted).actions == []
    assert get_position(restarted) is not None

    # The next poll finds the breach by scanning from the entry candle and
    # closes the trade exactly once.
    result = step(restarted, Sides("FLAT"), crash_call, bars)

    assert result.action == "CLOSE"
    assert order_ids() == [f"{trade_id}:open", f"stop:{trade_id}"]
    assert len(journal_rows()) == 1
    assert journal_rows()[0]["exit_reason"] == "stop loss"

    assert reconcile(restart()).actions == []


@pytest.mark.parametrize("path", ["entry_bar", "scan"])
def test_crash_after_the_stop_order_but_before_the_position_closed_aborts(
    path, crash_patch
):
    runner, trade_id, stop_id, bars, crash_call = drive_to_crash(
        path, "after_broker_before_position", crash_patch
    )

    assert stop_id in order_ids()
    assert get_position(runner) is not None
    assert journal_rows() == []

    crash_patch.undo()
    restarted = restart()
    ledger_before = load_broker_orders()

    with pytest.raises(ReconciliationError) as excinfo:
        reconcile(restarted)

    message = str(excinfo.value)

    assert stop_id in message
    assert "position record is still open" in message
    assert load_broker_orders() == ledger_before  # nothing was re-sent


@pytest.mark.parametrize("path", ["entry_bar", "scan"])
def test_crash_after_the_position_closed_but_before_the_journal_row_aborts(
    path, crash_patch
):
    """
    The window the old reconciliation could not see: the intent is EXECUTED,
    the broker is flat and the position record is gone, so holdings agree,
    yet the trade has no journal row.
    """
    runner, trade_id, stop_id, bars, crash_call = drive_to_crash(
        path, "after_position_before_journal", crash_patch
    )

    assert stop_id in order_ids()
    assert get_position(runner) is None
    assert journal_rows() == []

    crash_patch.undo()
    restarted = restart()
    ledger_before = load_broker_orders()

    with pytest.raises(ReconciliationError) as excinfo:
        reconcile(restarted)

    message = str(excinfo.value)

    assert stop_id in message
    assert "no journal row" in message
    assert "incomplete" in message
    assert load_broker_orders() == ledger_before
    assert journal_rows() == []  # recovery never fabricates a trade record


@pytest.mark.parametrize("path", ["entry_bar", "scan"])
def test_crash_after_every_write_has_completed_reconciles_cleanly(
    path, crash_patch
):
    runner, trade_id, stop_id, bars, crash_call = drive_to_crash(
        path, "after_journal", crash_patch
    )

    assert stop_id in order_ids()
    assert get_position(runner) is None
    assert len(journal_rows()) == 1

    crash_patch.undo()
    restarted = restart()

    assert reconcile(restarted).actions == []

    cash = restarted.execution_engine.broker.cash
    orders = load_broker_orders()

    again = step(restarted, Sides("FLAT"), crash_call, bars)

    assert again.action == "HOLD"
    assert load_broker_orders() == orders
    assert restarted.execution_engine.broker.cash == cash
    assert len(journal_rows()) == 1


def test_stop_journal_row_that_disagrees_with_its_stop_order_fails_closed():
    runner, trade_id = stopped_trade()

    sql(
        "UPDATE trade_journal SET exit_price = exit_price - 3 WHERE trade_id = ?",
        (trade_id,),
    )

    restarted = restart()

    with pytest.raises(ReconciliationError, match="exit price"):
        reconcile(restarted)


def test_stop_journal_row_with_the_wrong_exit_reason_fails_closed():
    runner, trade_id = stopped_trade()

    sql(
        "UPDATE trade_journal SET exit_reason = 'manual' WHERE trade_id = ?",
        (trade_id,),
    )

    restarted = restart()

    with pytest.raises(ReconciliationError, match="exit reason"):
        reconcile(restarted)


def test_two_stop_orders_for_one_trade_fail_closed():
    runner, trade_id = stopped_trade()

    # A second stop order recorded under the scan id for the same trade.
    runner.execution_engine.broker.execute_market_order(
        symbol="BTCUSDT",
        side="SELL",
        quantity=1.0,
        price=98.5,
        timestamp=at(1),
        order_id=f"stop:{trade_id}",
    )

    restarted = restart()

    with pytest.raises(ReconciliationError, match="more than one stop order"):
        reconcile(restarted)


# ---------------------------------------------------------------------------
# 2b. A stop order is only valid next to its originating open order
# ---------------------------------------------------------------------------
#
# These states are otherwise COMPLETE: the intent is EXECUTED, the position
# is closed and the journal row agrees with the stop order. Only the open
# order (or the stop's agreement with it) is wrong.


@pytest.mark.parametrize("path", ["entry_bar", "scan"])
def test_stop_order_whose_open_order_is_missing_fails_closed(path):
    factory, stop_fmt = STOPPED_TRADES[path]
    runner, trade_id = factory()

    assert load_broker_order(stop_fmt.format(tid=trade_id))["status"] == "FILLED"

    sql("DELETE FROM broker_orders WHERE order_id = ?", (f"{trade_id}:open",))

    restarted = restart()

    with pytest.raises(ReconciliationError) as excinfo:
        reconcile(restarted)

    message = str(excinfo.value)

    assert "no FILLED open order" in message
    assert stop_fmt.format(tid=trade_id) in message
    assert f"{trade_id}:open" in message


@pytest.mark.parametrize("path", ["entry_bar", "scan"])
def test_stop_order_whose_open_order_was_reversed_fails_closed(path):
    factory, stop_fmt = STOPPED_TRADES[path]
    runner, trade_id = factory()

    sql(
        "UPDATE broker_orders SET status = 'REVERSED' WHERE order_id = ?",
        (f"{trade_id}:open",),
    )

    restarted = restart()

    with pytest.raises(ReconciliationError, match="no FILLED open order"):
        reconcile(restarted)


@pytest.mark.parametrize("path", ["entry_bar", "scan"])
def test_stop_order_for_a_different_symbol_than_the_open_order_fails_closed(path):
    factory, stop_fmt = STOPPED_TRADES[path]
    runner, trade_id = factory()

    sql(
        "UPDATE broker_orders SET symbol = 'ETHUSDT' WHERE order_id = ?",
        (stop_fmt.format(tid=trade_id),),
    )

    restarted = restart()

    with pytest.raises(ReconciliationError) as excinfo:
        reconcile(restarted)

    message = str(excinfo.value)

    assert "contradicts open order" in message
    assert "symbol (ETHUSDT vs BTCUSDT)" in message


@pytest.mark.parametrize("path", ["entry_bar", "scan"])
def test_stop_order_on_the_same_side_as_the_open_order_fails_closed(path):
    """A BUY open must be closed by a SELL; a BUY 'stop' cannot close it."""
    factory, stop_fmt = STOPPED_TRADES[path]
    runner, trade_id = factory()

    sql(
        "UPDATE broker_orders SET side = 'BUY' WHERE order_id = ?",
        (stop_fmt.format(tid=trade_id),),
    )

    restarted = restart()

    with pytest.raises(ReconciliationError) as excinfo:
        reconcile(restarted)

    message = str(excinfo.value)

    assert "contradicts open order" in message
    assert "side (BUY" in message
    assert "requires a SELL close" in message


@pytest.mark.parametrize("path", ["entry_bar", "scan"])
def test_stop_order_that_precedes_its_open_order_fails_closed(path):
    factory, stop_fmt = STOPPED_TRADES[path]
    runner, trade_id = factory()

    sql(
        "UPDATE broker_orders SET timestamp = ? WHERE order_id = ?",
        (at(0).isoformat(), stop_fmt.format(tid=trade_id)),
    )

    restarted = restart()

    with pytest.raises(ReconciliationError, match="stop precedes the open order"):
        reconcile(restarted)


@pytest.mark.parametrize("path", ["entry_bar", "scan"])
def test_consistent_stop_and_open_orders_still_reconcile_cleanly(path):
    factory, _ = STOPPED_TRADES[path]
    factory()

    assert reconcile(restart()).actions == []


# ---------------------------------------------------------------------------
# 3. In-process rollback keeps the ledger truthful
# ---------------------------------------------------------------------------


def test_in_process_stop_close_failure_marks_the_ledger_reversed_and_does_not_abort_startup(
    crash_patch,
):
    """
    An ordinary Exception during the stop close is rolled back in-process
    (position, risk and broker restored). The rolled-back stop order must be
    marked REVERSED; if it stayed FILLED, reconciliation would see an applied
    stop on a still-open position and abort startup falsely.
    """
    runner = make_runner()
    strategy = Sides("LONG", "FLAT", "FLAT", atr=1.0)

    step(runner, strategy, 0, ENTRY_BARS)

    def fail(**kwargs):
        raise RuntimeError("journal disk full")

    crash_patch.setattr("app.trading.execution.save_trade", fail)

    with pytest.raises(RuntimeError, match="journal disk full"):
        step(runner, strategy, 1, ENTRY_BARS)

    trade_id = intents()[0].intent_id

    assert load_broker_order(f"{trade_id}:stop")["status"] == "REVERSED"
    assert get_position(runner) is not None
    assert journal_rows() == []

    crash_patch.undo()
    restarted = restart()

    assert reconcile(restarted).actions == []

    # The burned order id can never be replayed as success...
    replay = restarted.execution_engine.broker.execute_market_order(
        symbol="BTCUSDT",
        side="SELL",
        quantity=1.0,
        price=98.5,
        timestamp=at(1),
        order_id=f"{trade_id}:stop",
    )

    assert replay.replayed is True and replay.success is False

    # ...and the next poll closes the trade once, via the scan order id.
    result = step(restarted, Sides("FLAT"), 1, ENTRY_BARS)

    assert result.action == "CLOSE"
    assert len(journal_rows()) == 1
    assert order_ids().count(f"stop:{trade_id}") == 1
    assert reconcile(restart()).actions == []
