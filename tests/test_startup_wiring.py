"""
Production startup: defer_execution is wired through app.main, defaults to
False, is never silently enabled, and reconciliation gates startup when on.

app.main.main() is exercised with its network and loop collaborators
replaced by stubs; nothing here touches Binance or the real database.
"""

import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

import app.main as main_module
from app.database import connection as connection_module
from app.trading.reconciliation import ReconciliationError, ReconciliationReport


class Captured:
    runner = None
    orchestrator_built = False
    reconcile_calls = 0


@pytest.fixture
def startup(monkeypatch):
    Captured.runner = None
    Captured.orchestrator_built = False
    Captured.reconcile_calls = 0

    class StubProvider:
        pass

    class StubWarmup:
        def __init__(self, **kwargs):
            pass

        async def warmup(self):
            return {}

    class StubCollector:
        def __init__(self, **kwargs):
            pass

    class StubOrchestrator:
        def __init__(self, *, collector, trading_service, strategies, interval_seconds):
            Captured.orchestrator_built = True
            Captured.runner = trading_service.coordinator.runner

        async def run(self):
            return None

    monkeypatch.setattr(main_module, "BinanceProvider", StubProvider)
    monkeypatch.setattr(main_module, "MarketWarmup", StubWarmup)
    monkeypatch.setattr(main_module, "MarketCollector", StubCollector)
    monkeypatch.setattr(main_module, "TradingOrchestrator", StubOrchestrator)

    def configure(defer, reconcile=None):
        monkeypatch.setattr(
            main_module,
            "settings",
            SimpleNamespace(
                environment="test",
                symbols=["BTCUSDT"],
                market_poll_interval_seconds=60,
                defer_execution=defer,
            ),
        )

        def fake_reconcile(**kwargs):
            Captured.reconcile_calls += 1

            if reconcile is not None:
                return reconcile(**kwargs)

            return ReconciliationReport()

        monkeypatch.setattr(main_module, "reconcile_trading_state", fake_reconcile)

    return configure


def run_main():
    asyncio.run(main_module.main())


def test_default_startup_keeps_deferred_execution_off(startup):
    startup(defer=False)

    run_main()

    assert Captured.runner.defer_execution is False
    assert Captured.reconcile_calls == 0


def test_enabled_setting_reaches_the_runner_and_reconciles_first(startup):
    startup(defer=True)

    run_main()

    assert Captured.runner.defer_execution is True
    assert Captured.reconcile_calls == 1


def test_startup_creates_the_intent_table_before_any_lookup(startup):
    startup(defer=False)

    run_main()

    raw = sqlite3.connect(connection_module.DATABASE_PATH)
    tables = {
        r[0]
        for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    raw.close()

    assert "pending_intents" in tables


def test_unreconcilable_state_aborts_startup_before_trading_begins(startup):
    def unsafe(**kwargs):
        raise ReconciliationError("broker and position records disagree")

    startup(defer=True, reconcile=unsafe)

    with pytest.raises(SystemExit) as excinfo:
        run_main()

    assert "cannot be reconciled safely" in str(excinfo.value)
    assert "disagree" in str(excinfo.value)
    assert Captured.orchestrator_built is False
    assert Captured.runner is None

