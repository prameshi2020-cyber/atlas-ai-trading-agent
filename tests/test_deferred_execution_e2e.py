"""
Cross-Stage Integration Tests: Deferred execution end-to-end flows
(stop-loss, reversal, entry-bar stop) verifying intent state machine and journal.
"""

import pytest

from app.trading import intent_manager
from tests.test_deferred_execution import (
    Sides,
    at,
    bar,
    get_position,
    journal_rows,
    make_runner,
)


def test_e2e_deferred_open_then_stop_loss_updates_intent_and_journal():
    runner = make_runner()
    b0 = bar(0, 100.0, 101.0, 99.0, 100.0)
    b1 = bar(1, 100.0, 102.0, 99.5, 101.0)
    b2 = bar(2, 101.0, 101.0, 90.0, 92.0)

    # Bar 0: signal creates PENDING intent
    r0 = runner.process_candles(
        symbol="BTCUSDT",
        candles=[b0],
        strategy=Sides("LONG"),
        timestamp=at(0),
    )
    assert r0.action == "PERSISTED_INTENT"
    pending = intent_manager.load_pending_intents(status="PENDING")
    assert len(pending) == 1

    # Bar 1: intent executes at b1.open (100.0); position opened
    r1 = runner.process_candles(
        symbol="BTCUSDT",
        candles=[b0, b1],
        strategy=Sides("FLAT"),
        timestamp=at(1),
    )
    assert r1.action == "INTENT_EXECUTED"
    assert get_position(runner) is not None
    assert intent_manager.get_intent(pending[0].intent_id).status == "EXECUTED"

    # Bar 2: low breaches stop -> position closed and journaled
    r2 = runner.process_candles(
        symbol="BTCUSDT",
        candles=[b0, b1, b2],
        strategy=Sides("FLAT"),
        timestamp=at(2),
    )
    assert r2.action == "CLOSE"
    assert r2.reason == "stop loss"
    assert get_position(runner) is None

    rows = journal_rows()
    assert len(rows) == 1
    assert rows[0]["exit_reason"] == "stop loss"
    assert rows[0]["trade_id"] == pending[0].intent_id


def test_e2e_deferred_reversal_closes_long_and_opens_short():
    runner = make_runner()
    b0 = bar(0, 100.0, 101.0, 99.0, 100.0)
    b1 = bar(1, 100.0, 102.0, 99.5, 101.0)
    b2 = bar(2, 101.0, 102.0, 100.5, 101.5)

    # Open LONG via deferred intent
    runner.process_candles(
        symbol="BTCUSDT", candles=[b0], strategy=Sides("LONG"), timestamp=at(0)
    )
    r1 = runner.process_candles(
        symbol="BTCUSDT", candles=[b0, b1], strategy=Sides("SHORT"), timestamp=at(1)
    )
    assert r1.action == "INTENT_EXECUTED"
    pos_long = get_position(runner)
    assert pos_long is not None and pos_long.side == "LONG"

    # Bar 2: SHORT intent executes -> reverses LONG to SHORT
    r2 = runner.process_candles(
        symbol="BTCUSDT", candles=[b0, b1, b2], strategy=Sides("FLAT"), timestamp=at(2)
    )
    assert r2.action == "INTENT_EXECUTED"
    pos_short = get_position(runner)
    assert pos_short is not None and pos_short.side == "SHORT"

    rows = journal_rows()
    assert len(rows) == 1
    assert rows[0]["side"] == "LONG"
    assert rows[0]["exit_reason"] == "strategy reversal"


def test_e2e_deferred_entry_bar_stop_opens_and_closes_same_bar():
    runner = make_runner()
    b0 = bar(0, 100.0, 101.0, 99.0, 100.0)
    # Opens at 100.0, then plunges to 85.0 on the entry bar itself
    b1 = bar(1, 100.0, 100.5, 85.0, 88.0)

    r0 = runner.process_candles(
        symbol="BTCUSDT", candles=[b0], strategy=Sides("LONG"), timestamp=at(0)
    )
    assert r0.action == "PERSISTED_INTENT"
    intent_id = intent_manager.load_pending_intents(status="PENDING")[0].intent_id

    r1 = runner.process_candles(
        symbol="BTCUSDT", candles=[b0, b1], strategy=Sides("FLAT"), timestamp=at(1)
    )
    assert r1.action == "INTENT_EXECUTED"
    assert get_position(runner) is None
    assert intent_manager.get_intent(intent_id).status == "EXECUTED"

    rows = journal_rows()
    assert len(rows) == 1
    assert rows[0]["trade_id"] == intent_id
    assert rows[0]["exit_reason"] == "stop loss"
