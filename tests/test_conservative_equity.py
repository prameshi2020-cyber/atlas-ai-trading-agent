"""
Regression tests for conservative_equity with LONG, SHORT, slippage_bps, and fee_rate.
"""

from datetime import datetime, timezone

import pytest

from app.database.models import initialize_paper_broker_database
from app.trading.broker import PaperBroker
from app.trading.price_provider import PortfolioEquityError


T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_conservative_equity_atlas.db"
    monkeypatch.setattr("app.database.connection.DATABASE_PATH", db_file, raising=False)
    monkeypatch.setattr("app.database.connection.DB_PATH", db_file, raising=False)
    monkeypatch.setattr("app.database.models.DB_PATH", db_file, raising=False)
    initialize_paper_broker_database()


def test_conservative_equity_matches_portfolio_equity_when_zero_friction():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001, slippage_bps=5.0)
    broker.positions = {"BTCUSDT": 0.5, "ETHUSDT": -2.0}
    marks = {"BTCUSDT": 50_000.0, "ETHUSDT": 2_000.0}

    assert broker.conservative_equity(
        mark_prices=marks,
        slippage_bps=0.0,
        fee_rate=0.0,
    ) == pytest.approx(broker.portfolio_equity(mark_prices=marks))


def test_conservative_equity_penalizes_long_and_short_with_slippage_and_fee():
    broker = PaperBroker(initial_cash=10_000.0, fee_rate=0.001, slippage_bps=50.0)
    broker.positions = {"BTCUSDT": 1.0, "ETHUSDT": -2.0}
    marks = {"BTCUSDT": 1000.0, "ETHUSDT": 500.0}

    # s = 50 bps = 0.005, f = 0.001
    # LONG BTC: 1.0 * 1000 * (1 - 0.005) * (1 - 0.001) = 995 * 0.999 = 994.005
    # SHORT ETH liability: 2.0 * 500 * (1 + 0.005) * (1 + 0.001) = 1000 * 1.005 * 1.001 = 1006.005
    expected = 10_000.0 + 994.005 - 1006.005
    raw_eq = broker.portfolio_equity(mark_prices=marks)
    cons_eq = broker.conservative_equity(
        mark_prices=marks,
        slippage_bps=50.0,
        fee_rate=0.001,
    )

    assert cons_eq == pytest.approx(expected)
    assert cons_eq < raw_eq


@pytest.mark.parametrize(
    "kwargs",
    [
        {"slippage_bps": -1.0, "fee_rate": 0.001},
        {"slippage_bps": 10_000.0, "fee_rate": 0.001},
        {"slippage_bps": True, "fee_rate": 0.001},
        {"slippage_bps": 10.0, "fee_rate": -0.001},
        {"slippage_bps": 10.0, "fee_rate": False},
    ],
)
def test_conservative_equity_rejects_invalid_rates(kwargs):
    broker = PaperBroker(initial_cash=10_000.0)
    with pytest.raises(PortfolioEquityError):
        broker.conservative_equity(mark_prices={}, **kwargs)
