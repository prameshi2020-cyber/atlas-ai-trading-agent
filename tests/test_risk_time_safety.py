"""
RiskManager time safety: the trading day only moves forward, and the daily
equity baseline is correct however the new day is first observed.
"""

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from app.database import connection as connection_module
from app.database.models import initialize_risk_state_database
from app.risk.manager import RiskManager
from app.risk.models import RiskConfig


DAY1 = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
DAY2 = DAY1 + timedelta(days=1)
DAY3 = DAY1 + timedelta(days=2)


def make_manager(equity=10_000.0, **config):
    return RiskManager(
        initial_equity=equity,
        config=RiskConfig(
            daily_loss_limit_pct=config.pop("daily_loss_limit_pct", 0.03),
            max_drawdown_pct=config.pop("max_drawdown_pct", 0.50),
            max_concurrent_positions=config.pop("max_concurrent_positions", 3),
            **config,
        ),
    )


def test_stale_update_equity_cannot_move_the_day_backwards():
    manager = make_manager()

    manager.update_equity(equity=10_000.0, timestamp=DAY2)
    manager.record_realized_pnl(pnl=-100.0, timestamp=DAY2)

    manager.update_equity(equity=9_900.0, timestamp=DAY1)

    assert manager.state.current_day == DAY2.date().isoformat()
    assert manager.state.realized_daily_pnl == pytest.approx(-100.0)


def test_stale_realized_pnl_cannot_reset_daily_counters():
    manager = make_manager()

    manager.update_equity(equity=10_000.0, timestamp=DAY2)
    manager.record_realized_pnl(pnl=-250.0, timestamp=DAY2)

    baseline = manager.state.day_start_equity

    manager.record_realized_pnl(pnl=-10.0, timestamp=DAY1)

    assert manager.state.current_day == DAY2.date().isoformat()
    assert manager.state.day_start_equity == baseline
    # The stale loss is added to today's counter; it never erases it.
    assert manager.state.realized_daily_pnl == pytest.approx(-260.0)


def test_stale_evaluate_trade_does_not_clear_the_daily_loss_state():
    manager = make_manager()

    manager.update_equity(equity=10_000.0, timestamp=DAY2)
    manager.record_realized_pnl(pnl=-250.0, timestamp=DAY2)

    manager.evaluate_trade(
        equity=9_750.0,
        entry_price=100.0,
        stop_price=95.0,
        timestamp=DAY1,
    )

    assert manager.state.current_day == DAY2.date().isoformat()
    assert manager.state.realized_daily_pnl == pytest.approx(-250.0)


def test_stale_event_cannot_bypass_an_active_daily_loss_halt():
    manager = make_manager()

    manager.update_equity(equity=10_000.0, timestamp=DAY2)
    manager.record_realized_pnl(pnl=-301.0, timestamp=DAY2)

    assert manager.state.halted is True

    decision = manager.evaluate_trade(
        equity=9_699.0,
        entry_price=100.0,
        stop_price=95.0,
        timestamp=DAY1,
    )

    assert decision.allowed is False
    assert manager.state.halted is True
    assert manager.state.realized_daily_pnl == pytest.approx(-301.0)


def test_earlier_time_on_the_same_day_changes_nothing():
    manager = make_manager()

    manager.update_equity(equity=10_000.0, timestamp=DAY1)
    manager.record_realized_pnl(pnl=-50.0, timestamp=DAY1)
    manager.update_equity(
        equity=9_950.0, timestamp=DAY1 - timedelta(hours=3)
    )

    assert manager.state.current_day == DAY1.date().isoformat()
    assert manager.state.realized_daily_pnl == pytest.approx(-50.0)


def test_rollover_from_realized_pnl_uses_the_last_known_equity():
    """
    The first event of a new day is a stop-loss close: it carries PnL but no
    equity. The daily baseline must be the last equity observed, not the
    stale value from an earlier day.
    """
    manager = make_manager()

    manager.update_equity(equity=10_000.0, timestamp=DAY1)
    manager.update_equity(equity=12_000.0, timestamp=DAY1 + timedelta(hours=5))

    manager.record_realized_pnl(pnl=-100.0, timestamp=DAY2)

    assert manager.state.day_start_equity == pytest.approx(12_000.0)
    assert manager.state.realized_daily_pnl == pytest.approx(-100.0)
    assert manager.state.halted is False


def test_daily_loss_limit_uses_the_rolled_baseline_not_the_initial_equity():
    manager = make_manager(daily_loss_limit_pct=0.03)

    manager.update_equity(equity=20_000.0, timestamp=DAY1)

    # 3% of 20,000 is 600; -300 would have halted against 10,000.
    manager.record_realized_pnl(pnl=-300.0, timestamp=DAY2)

    assert manager.state.halted is False

    manager.record_realized_pnl(pnl=-300.0, timestamp=DAY2)

    assert manager.state.halted is True


def test_equity_event_on_a_new_day_sets_the_baseline_to_that_equity():
    manager = make_manager()

    manager.update_equity(equity=10_000.0, timestamp=DAY1)
    manager.update_equity(equity=10_400.0, timestamp=DAY2)

    assert manager.state.day_start_equity == pytest.approx(10_400.0)
    assert manager.state.realized_daily_pnl == 0.0


def test_last_known_equity_survives_a_restart():
    manager = make_manager()
    manager.update_equity(equity=10_750.0, timestamp=DAY1)

    restarted = make_manager()
    assert restarted.load_state() is True

    assert restarted.state.last_known_equity == pytest.approx(10_750.0)

    restarted.record_realized_pnl(pnl=-10.0, timestamp=DAY2)

    assert restarted.state.day_start_equity == pytest.approx(10_750.0)


def test_legacy_risk_row_without_the_new_column_loads_safely(
    monkeypatch, tmp_path
):
    path = tmp_path / "legacy_risk.db"
    monkeypatch.setattr(connection_module, "DATABASE_PATH", path)
    monkeypatch.setattr(connection_module, "DATA_DIR", tmp_path)

    raw = sqlite3.connect(path)
    raw.execute(
        """
        CREATE TABLE risk_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            equity_peak REAL NOT NULL,
            day_start_equity REAL NOT NULL,
            realized_daily_pnl REAL NOT NULL,
            concurrent_positions INTEGER NOT NULL,
            current_day TEXT,
            halted INTEGER NOT NULL,
            halt_reason TEXT
        )
        """
    )
    raw.execute(
        "INSERT INTO risk_state VALUES (1, 11000, 10500, -20, 0, ?, 0, NULL)",
        (DAY1.date().isoformat(),),
    )
    raw.commit()
    raw.close()

    initialize_risk_state_database()

    manager = make_manager(equity=10_000.0)

    assert manager.load_state() is True
    assert manager.state.day_start_equity == pytest.approx(10_500.0)
    # NULL in the new column falls back to the persisted baseline.
    assert manager.state.last_known_equity == pytest.approx(10_500.0)
