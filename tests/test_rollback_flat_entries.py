"""
Rolling back a failed close must work even when the in-memory broker holds a
flat (0.0) entry for a symbol that was fully closed earlier in the process.

After a full close the broker keeps `{symbol: 0.0}` in memory (persistence
filters it out). A later close of ANOTHER symbol snapshots that dict; if the
close then fails, restoring the snapshot used to raise ValueError("cannot be
zero"), which replaced the original exception and could leave state
half-restored. restore_state() now normalises the snapshot first.
"""

import dataclasses
import sqlite3
from datetime import timedelta

import pytest

from app.database import connection as connection_module
from app.database.models import load_broker_order, load_paper_broker_state
from app.trading.broker import PaperBroker
from app.trading.journal import initialize_trade_journal

from tests.test_broker_order_ledger import TS, make_engine


@pytest.fixture
def scoped_patch(monkeypatch):
    """Nested scope so undoing it never undoes the DB-isolation patches."""
    with monkeypatch.context() as scoped:
        yield scoped


def journal_trade_ids():
    raw = sqlite3.connect(connection_module.DATABASE_PATH)
    try:
        return [r[0] for r in raw.execute("SELECT trade_id FROM trade_journal ORDER BY id")]
    finally:
        raw.close()


def two_symbol_engine():
    """ETHUSDT fully closed (flat entry left behind); BTCUSDT open."""
    engine = make_engine()
    initialize_trade_journal()

    engine.open_position(
        symbol="ETHUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TS,
        order_id="eth:open",
        trade_id="eth",
    )

    closed = engine.close_position(
        symbol="ETHUSDT",
        exit_price=101.0,
        timestamp=TS + timedelta(minutes=1),
        exit_reason="manual",
        order_id="eth:close",
    )

    assert closed.result.success

    # Step 1 precondition: the broker kept a flat entry in memory.
    assert engine.broker.positions.get("ETHUSDT") == 0.0
    assert "ETHUSDT" in engine.broker.positions

    opened = engine.open_position(
        symbol="BTCUSDT",
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TS + timedelta(minutes=2),
        order_id="btc:open",
        trade_id="btc",
    )

    assert opened.result.success

    return engine


def snapshot(engine):
    return {
        "cash": engine.broker.cash,
        "nonzero_positions": {
            s: q for s, q in engine.broker.positions.items() if q != 0.0
        },
        "risk": dataclasses.asdict(engine.risk_manager.state),
        "btc_position": dataclasses.replace(
            engine.position_manager.get_position("BTCUSDT")
        ),
    }


def assert_fully_restored(engine, before):
    # broker memory
    assert engine.broker.cash == before["cash"]
    assert engine.broker.positions == before["nonzero_positions"]
    assert "ETHUSDT" not in engine.broker.positions  # flat entry normalised away

    # broker disk agrees with memory
    cash, persisted = load_paper_broker_state()

    assert cash == before["cash"]
    assert persisted == before["nonzero_positions"]

    # ledger: the failed close is REVERSED, everything else untouched
    assert load_broker_order("btc:close")["status"] == "REVERSED"
    assert load_broker_order("btc:open")["status"] == "FILLED"
    assert load_broker_order("eth:open")["status"] == "FILLED"
    assert load_broker_order("eth:close")["status"] == "FILLED"

    # position manager
    assert engine.position_manager.get_position("BTCUSDT") == before["btc_position"]
    assert engine.position_manager.get_position("ETHUSDT") is None

    # risk state
    assert dataclasses.asdict(engine.risk_manager.state) == before["risk"]

    # journal: only the completed ETH trade
    assert journal_trade_ids() == ["eth"]


def test_failed_close_after_an_unrelated_full_close_rolls_back_without_masking(
    scoped_patch,
):
    engine = two_symbol_engine()
    before = snapshot(engine)

    def fail(**kwargs):
        raise RuntimeError("journal disk full")

    scoped_patch.setattr("app.trading.execution.save_trade", fail)

    # Step 3: the ORIGINAL exception surfaces, not a ValueError from the
    # rollback itself.
    with pytest.raises(RuntimeError, match="journal disk full") as excinfo:
        engine.close_position(
            symbol="BTCUSDT",
            exit_price=99.0,
            timestamp=TS + timedelta(minutes=3),
            exit_reason="manual",
            order_id="btc:close",
        )

    assert not isinstance(excinfo.value, ValueError)

    # Step 4: everything is restored consistently.
    assert_fully_restored(engine, before)


def test_failure_in_the_position_manager_also_rolls_back_cleanly(scoped_patch):
    engine = two_symbol_engine()
    before = snapshot(engine)

    def fail(**kwargs):
        raise RuntimeError("position store unavailable")

    scoped_patch.setattr(engine.position_manager, "close_position", fail)

    with pytest.raises(RuntimeError, match="position store unavailable"):
        engine.close_position(
            symbol="BTCUSDT",
            exit_price=99.0,
            timestamp=TS + timedelta(minutes=3),
            exit_reason="manual",
            order_id="btc:close",
        )

    assert_fully_restored(engine, before)


def test_system_is_usable_after_the_rolled_back_close(scoped_patch):
    engine = two_symbol_engine()

    def fail(**kwargs):
        raise RuntimeError("journal disk full")

    scoped_patch.setattr("app.trading.execution.save_trade", fail)

    with pytest.raises(RuntimeError):
        engine.close_position(
            symbol="BTCUSDT",
            exit_price=99.0,
            timestamp=TS + timedelta(minutes=3),
            exit_reason="manual",
            order_id="btc:close",
        )

    scoped_patch.undo()

    # The burned order id can never be replayed as a success...
    replayed = engine.close_position(
        symbol="BTCUSDT",
        exit_price=99.0,
        timestamp=TS + timedelta(minutes=4),
        exit_reason="manual",
        order_id="btc:close",
    )

    assert replayed.result.success is False
    assert replayed.result.replayed is True

    # ...but a fresh order id closes the trade normally.
    retry = engine.close_position(
        symbol="BTCUSDT",
        exit_price=99.0,
        timestamp=TS + timedelta(minutes=4),
        exit_reason="manual",
        order_id="btc:close:retry",
    )

    assert retry.result.success is True
    assert journal_trade_ids() == ["eth", "btc"]
    assert engine.position_manager.get_position("BTCUSDT") is None


# --- restore_state() directly -------------------------------------------------


def broker(cash=10_000.0):
    return PaperBroker(initial_cash=cash, fee_rate=0.001)


def test_restore_state_drops_flat_entries_and_keeps_every_nonzero_position():
    b = broker()

    snapshot_positions = {
        "ETHUSDT": 0.0,
        "BTCUSDT": 3.5,
        "SOLUSDT": -2.25,   # short
        "XRPUSDT": 1e-13,   # below the flat tolerance
    }

    b.restore_state(cash=9_500.0, positions=snapshot_positions)

    assert b.cash == 9_500.0
    assert b.positions == {"BTCUSDT": 3.5, "SOLUSDT": -2.25}

    cash, persisted = load_paper_broker_state()

    assert cash == 9_500.0
    assert persisted == {"BTCUSDT": 3.5, "SOLUSDT": -2.25}


def test_restore_state_does_not_mutate_the_callers_snapshot():
    b = broker()
    snapshot_positions = {"ETHUSDT": 0.0, "BTCUSDT": 1.0}

    b.restore_state(cash=9_000.0, positions=snapshot_positions)

    assert snapshot_positions == {"ETHUSDT": 0.0, "BTCUSDT": 1.0}
    assert b.positions is not snapshot_positions


def test_restore_state_with_only_flat_entries_restores_an_empty_book():
    b = broker()
    b.positions = {"BTCUSDT": 1.0}

    b.restore_state(cash=10_000.0, positions={"ETHUSDT": 0.0, "BTCUSDT": 0.0})

    assert b.positions == {}


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_restore_state_still_rejects_non_finite_quantities_without_changing_state(bad):
    b = broker()
    b.positions = {"BTCUSDT": 2.0}

    with pytest.raises(ValueError, match="finite"):
        b.restore_state(cash=9_000.0, positions={"BTCUSDT": bad})

    assert b.cash == 10_000.0
    assert b.positions == {"BTCUSDT": 2.0}


@pytest.mark.parametrize("bad", [-1.0, float("nan"), float("inf"), float("-inf")])
def test_restore_state_still_rejects_invalid_cash(bad):
    # Zero cash is legitimate since Phase 3 P3 (full cash deployment):
    # only negative and non-finite cash is rejected.
    b = broker()

    with pytest.raises(ValueError, match="cash"):
        b.restore_state(cash=bad, positions={})
