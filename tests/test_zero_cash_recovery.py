"""
Stage 4: Zero-cash recovery and cash-vs-equity distinction tests.
"""

from datetime import datetime, timezone

import pytest

from app.risk.manager import RiskManager
from app.risk.models import RiskConfig
from app.trading.broker import PaperBroker


TS = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_stage4_atlas.db"
    monkeypatch.setattr("app.database.connection.DB_PATH", db_file, raising=False)
    monkeypatch.setattr("app.database.models.DB_PATH", db_file, raising=False)


def test_zero_fee_buy_spends_all_cash_and_roundtrips_state():
    broker = PaperBroker(initial_cash=100.0, fee_pct=0.0)
    result = broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=1.0,
        price=100.0,
        timestamp=TS,
        order_id="ord-zero-fee-all-in",
    )

    assert result.success is True
    assert broker.cash == pytest.approx(0.0)
    assert broker.positions == {"BTCUSDT": pytest.approx(1.0)}

    # Round-trip via save_state / load_state on a fresh broker instance
    broker.save_state()
    reloaded = PaperBroker(initial_cash=500.0, fee_pct=0.0)
    assert reloaded.load_state() is True
    assert reloaded.cash == pytest.approx(0.0)
    assert reloaded.positions == {"BTCUSDT": pytest.approx(1.0)}

    # restore_state also accepts cash == 0.0
    reloaded.restore_state(cash=0.0, positions={"BTCUSDT": 1.0})
    assert reloaded.cash == pytest.approx(0.0)


def test_with_fees_full_notional_buy_is_rejected_and_cash_never_goes_negative():
    broker = PaperBroker(initial_cash=100.0, fee_pct=0.1)
    result = broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=1.0,
        price=100.0,
        timestamp=TS,
        order_id="ord-fee-exceeds-cash",
    )

    assert result.success is False
    assert broker.cash == pytest.approx(100.0)
    assert broker.positions == {}


def test_zero_cash_still_has_positive_portfolio_equity_for_risk_manager():
    broker = PaperBroker(initial_cash=100.0, fee_pct=0.0)
    buy_result = broker.execute_market_order(
        symbol="BTCUSDT",
        side="BUY",
        quantity=1.0,
        price=100.0,
        timestamp=TS,
        order_id="ord-zero-cash-equity",
    )
    assert buy_result.success is True
    assert broker.cash == pytest.approx(0.0)

    portfolio_equity = broker.equity(symbol="BTCUSDT", market_price=100.0)
    assert portfolio_equity == pytest.approx(100.0)

    risk_mgr = RiskManager(
        initial_equity=100.0,
        config=RiskConfig(
            risk_per_trade=0.01,
            maximum_position_pct=1.0,
            minimum_position_size=0.0,
            max_concurrent_positions=2,
            daily_loss_limit_pct=0.10,
            max_drawdown_pct=0.20,
        ),
    )

    # RiskManager accepts positive portfolio equity even when cash is 0.0
    # (no zero-equity ValueError; sizing is bounded by cash_available=0.0).
    decision = risk_mgr.evaluate_trade(
        equity=portfolio_equity,
        entry_price=100.0,
        stop_price=95.0,
        timestamp=TS,
        cash_available=broker.cash,
    )
    assert decision.allowed is False
    assert decision.quantity == 0.0
