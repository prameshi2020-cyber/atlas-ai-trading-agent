from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from urllib.request import urlopen

from app.market.status_store import read_market_status, write_market_status
from app.dashboard_server import build_handler


class Report:
    def to_dict(self):
        return {
            "status": "PARTIAL",
            "healthy": False,
            "completed_at": datetime(2026, 12, 23, tzinfo=timezone.utc).isoformat(),
            "timeframe": "1m",
            "tickers": {"status": "HEALTHY", "requested_symbols": ["BTCUSDT"],
                        "received_symbols": ["BTCUSDT"], "saved_symbols": ["BTCUSDT"],
                        "missing_symbols": [], "fetch_errors": {}, "save_errors": {}},
            "candles": {"status": "PARTIAL", "requested_symbols": ["BTCUSDT", "ETHUSDT"],
                        "received_symbols": ["BTCUSDT"], "saved_symbols": ["BTCUSDT"],
                        "missing_symbols": ["ETHUSDT"], "fetch_errors": {"ETHUSDT": "timeout"},
                        "save_errors": {}},
        }


def test_market_status_store_writes_and_reads_json_atomically(tmp_path):
    destination = tmp_path / "market" / "latest.json"
    written = write_market_status(Report(), destination)

    assert written == destination
    payload = read_market_status(destination)
    assert payload["status"] == "PARTIAL"
    assert payload["candles"]["missing_symbols"] == ["ETHUSDT"]
    assert not destination.with_name("latest.json.tmp").exists()


def test_market_status_store_returns_none_for_missing_or_invalid_file(tmp_path):
    destination = tmp_path / "missing.json"
    assert read_market_status(destination) is None
    destination.write_text("{invalid", encoding="utf-8")
    assert read_market_status(destination) is None


def test_dashboard_api_serves_latest_market_status_and_no_cache(tmp_path):
    status_path = tmp_path / "latest.json"
    write_market_status(Report(), status_path)
    index_path = tmp_path / "index.html"
    index_path.write_text("<h1>ATLAS test</h1>", encoding="utf-8")

    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        build_handler(status_path=status_path, index_path=index_path),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urlopen(f"http://127.0.0.1:{server.server_port}/api/market-status") as response:
            payload = json.loads(response.read().decode("utf-8"))
            assert response.status == 200
            assert response.headers["Cache-Control"] == "no-store, max-age=0"
        assert payload["status"] == "PARTIAL"
        assert payload["candles"]["missing_symbols"] == ["ETHUSDT"]

        with urlopen(f"http://127.0.0.1:{server.server_port}/") as response:
            assert b"ATLAS test" in response.read()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_dashboard_api_returns_waiting_before_first_collection(tmp_path):
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        build_handler(
            status_path=tmp_path / "not-created.json",
            index_path=tmp_path / "index.html",
        ),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urlopen(f"http://127.0.0.1:{server.server_port}/api/market-status") as response:
            payload = json.loads(response.read().decode("utf-8"))
        assert payload["status"] == "WAITING"
        assert payload["healthy"] is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_orchestrator_calls_optional_market_status_writer():
    import asyncio
    from app.trading.orchestrator import TradingOrchestrator
    from app.trading.runner import RunnerResult

    class Collection:
        healthy = True

        def to_dict(self):
            return {"status": "HEALTHY"}

    collection = Collection()

    class Collector:
        async def collect_once(self):
            return collection

    class TradingService:
        def process_symbol(self, **kwargs):
            return RunnerResult(action="HOLD", execution=None, reason="test")

    captured = []
    orchestrator = TradingOrchestrator(
        collector=Collector(),
        trading_service=TradingService(),
        strategies={"BTCUSDT": object()},
        market_status_writer=captured.append,
    )

    asyncio.run(orchestrator.run_once())

    assert captured == [collection]
    assert orchestrator.last_market_collection_report is collection

def test_dashboard_market_chart_and_paper_portfolio_endpoints(tmp_path):
    import sqlite3
    from datetime import datetime, timezone
    from urllib.request import urlopen
    from app.dashboard_server import build_handler

    database_path = tmp_path / "atlas.sqlite"
    connection = sqlite3.connect(database_path)
    connection.executescript(
        """
        CREATE TABLE market_candles (
            id INTEGER PRIMARY KEY, symbol TEXT, timeframe TEXT,
            open REAL, high REAL, low REAL, close REAL, volume REAL, timestamp TEXT
        );
        CREATE TABLE market_ticks (
            id INTEGER PRIMARY KEY, symbol TEXT, price REAL, timestamp TEXT,
            price_change_24h REAL, high_24h REAL, low_24h REAL, volume_24h REAL
        );
        CREATE TABLE paper_account (id INTEGER PRIMARY KEY, cash REAL NOT NULL);
        CREATE TABLE paper_positions (symbol TEXT PRIMARY KEY, quantity REAL NOT NULL);
        INSERT INTO market_candles VALUES
            (1, 'BTCUSDT', '1m', 100, 110, 95, 105, 12, '2026-12-23T10:00:00+00:00');
        INSERT INTO market_ticks VALUES
            (1, 'BTCUSDT', 105, '2026-12-23T10:00:00+00:00', 1.5, 110, 95, 250);
        INSERT INTO paper_account VALUES (1, 1000);
        INSERT INTO paper_positions VALUES ('BTCUSDT', 2);
        """
    )
    connection.execute(
        "UPDATE market_ticks SET timestamp=?",
        (datetime.now(timezone.utc).isoformat(),),
    )
    connection.execute(
        "UPDATE market_candles SET timestamp=?",
        (datetime.now(timezone.utc).isoformat(),),
    )
    connection.commit()
    connection.close()

    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        build_handler(
            status_path=tmp_path / "no-status.json",
            index_path=tmp_path / "index.html",
            database_path=database_path,
        ),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        with urlopen(base + "/api/market-symbols") as response:
            symbols = json.loads(response.read().decode("utf-8"))
        assert symbols["symbols"] == ["BTCUSDT"]

        with urlopen(base + "/api/market-overview") as response:
            overview = json.loads(response.read().decode("utf-8"))
        assert overview["symbols"][0]["price"] == 105
        assert overview["symbols"][0]["change_24h"] == 1.5

        with urlopen(base + "/api/market-data?symbol=BTCUSDT&timeframe=1m") as response:
            chart = json.loads(response.read().decode("utf-8"))
        assert chart["count"] == 1
        assert chart["candles"][0]["close"] == 105

        with urlopen(base + "/api/portfolio") as response:
            portfolio = json.loads(response.read().decode("utf-8"))
        assert portfolio["status"] == "HEALTHY"
        assert portfolio["cash"] == 1000
        assert portfolio["equity"] == 1210
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_dashboard_exposes_read_only_risk_and_knowledge_endpoints(tmp_path):
    import sqlite3
    database_path = tmp_path / "atlas.sqlite"
    sqlite3.connect(database_path).close()
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        build_handler(
            status_path=tmp_path / "no-status.json",
            index_path=tmp_path / "index.html",
            database_path=database_path,
        ),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        with urlopen(base + "/api/risk-strategy") as response:
            risk = json.loads(response.read().decode("utf-8"))
        assert risk["status"] == "NOT_INITIALIZED"

        with urlopen(base + "/api/knowledge?q=perpetual%20funding") as response:
            knowledge = json.loads(response.read().decode("utf-8"))
        assert knowledge["available"] is True
        assert knowledge["results"][0]["id"] == "crypto_perpetual_funding"
        assert knowledge["sources"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_dashboard_serves_read_only_regime_backtest_report_and_waiting_state(tmp_path):
    report_path=tmp_path/"regime.json"
    server=ThreadingHTTPServer(
        ("127.0.0.1",0),
        build_handler(
            status_path=tmp_path/"no-status.json",
            index_path=tmp_path/"index.html",
            regime_backtest_path=report_path,
        ),
    )
    thread=threading.Thread(target=server.serve_forever,daemon=True)
    thread.start()
    try:
        base=f"http://127.0.0.1:{server.server_port}/api/regime-backtest"
        with urlopen(base) as response:
            waiting=json.loads(response.read().decode("utf-8"))
        assert waiting["status"]=="WAITING"
        assert waiting["trading_enabled"] is False

        report={"schema_version":1,"status":"HEALTHY","pairs":[{"symbol":"BTCUSDT","timeframe":"1h"}],"trading_enabled":False}
        report_path.write_text(json.dumps(report),encoding="utf-8")
        with urlopen(base) as response:
            payload=json.loads(response.read().decode("utf-8"))
        assert payload["status"]=="HEALTHY"
        assert payload["pairs"][0]["symbol"]=="BTCUSDT"
        assert payload["trading_enabled"] is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_dashboard_serves_concurrent_portfolio_simulator_report_and_waiting_state(tmp_path):
    report_path = tmp_path / "portfolio.json"
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        build_handler(
            status_path=tmp_path / "no-status.json",
            index_path=tmp_path / "index.html",
            portfolio_simulator_path=report_path,
        ),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/api/portfolio-simulator"
        with urlopen(url) as response:
            waiting = json.loads(response.read().decode("utf-8"))
        assert waiting["status"] == "WAITING"
        assert waiting["trading_enabled"] is False
        assert waiting["execution_enabled"] is False

        report = {"schema_version": 1, "status": "HEALTHY",
                  "metrics": {"total_return_pct": 1.25, "max_drawdown_pct": 3.0},
                  "equity_curve": [{"equity": 10000}], "trades": [{"symbol": "BTCUSDT"}],
                  "trading_enabled": False, "execution_enabled": False}
        report_path.write_text(json.dumps(report), encoding="utf-8")
        with urlopen(url) as response:
            payload = json.loads(response.read().decode("utf-8"))
        assert payload["metrics"]["total_return_pct"] == 1.25
        assert "equity_curve" not in payload
        assert "trades" not in payload
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_dashboard_serves_read_only_trade_diagnostics_and_filter_experiments(tmp_path):
    diagnostics_path = tmp_path / "diagnostics.json"
    experiments_path = tmp_path / "experiments.json"
    entry_quality_path = tmp_path / "entry-quality.json"
    exit_policy_path = tmp_path / "exit-policy.json"
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        build_handler(
            status_path=tmp_path / "no-status.json",
            index_path=tmp_path / "index.html",
            trade_diagnostics_path=diagnostics_path,
            entry_filter_experiments_path=experiments_path,
            entry_quality_path=entry_quality_path,
            exit_policy_experiments_path=exit_policy_path,
        ),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/api/trade-diagnostics"
        with urlopen(url) as response:
            waiting = json.loads(response.read().decode("utf-8"))
        assert waiting["status"] == "WAITING"
        diagnostics = {"status": "HEALTHY", "all_oos_trades": 72, "trades": [{"symbol": "BTCUSDT"}], "by_symbol": {}}
        experiments = {"status": "HEALTHY", "variants": {"baseline": {"full_sample": {"total_return_pct": 1.0}}}}
        entry_quality = {"status": "HEALTHY", "trade_count": 72, "pnl_bridge": {"net_pnl_usd": -10.0}}
        exit_policy = {"status": "HEALTHY", "variants": {"baseline": {"walk_forward": {"median_oos_return_pct": -4.0}}}}
        diagnostics_path.write_text(json.dumps(diagnostics), encoding="utf-8")
        experiments_path.write_text(json.dumps(experiments), encoding="utf-8")
        entry_quality_path.write_text(json.dumps(entry_quality), encoding="utf-8")
        exit_policy_path.write_text(json.dumps(exit_policy), encoding="utf-8")
        with urlopen(url) as response:
            payload = json.loads(response.read().decode("utf-8"))
        assert payload["status"] == "HEALTHY"
        assert payload["trade_diagnostics"]["all_oos_trades"] == 72
        assert "trades" not in payload["trade_diagnostics"]
        assert payload["entry_quality"]["trade_count"] == 72
        assert payload["entry_quality"]["pnl_bridge"]["net_pnl_usd"] == -10.0
        assert payload["entry_filter_experiments"]["variants"]["baseline"]["full_sample"]["total_return_pct"] == 1.0
        assert payload["exit_policy_experiments"]["variants"]["baseline"]["walk_forward"]["median_oos_return_pct"] == -4.0
        assert payload["trading_enabled"] is False
        assert payload["execution_enabled"] is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_dashboard_serves_signal_forward_return_report_read_only(tmp_path):
    report_path = tmp_path / "signal-forward.json"
    report = {
        "status": "HEALTHY", "trading_enabled": False, "execution_enabled": False,
        "combined": {"1": {"raw": {"all_events": {"events": 5, "mean_net_return_pct": -0.2},
            "non_overlapping_events": {"events": 3}}}},
        "pairs": [], "warnings": ["Exploratory event study only."],
    }
    report_path.write_text(json.dumps(report), encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), build_handler(
        status_path=tmp_path / "no-status.json", index_path=tmp_path / "index.html",
        signal_forward_returns_path=report_path,
    ))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urlopen(f"http://127.0.0.1:{server.server_port}/api/signal-forward-returns") as response:
            payload = json.loads(response.read().decode("utf-8"))
        assert payload["status"] == "HEALTHY"
        assert payload["signal_forward_returns"]["combined"]["1"]["raw"]["all_events"]["events"] == 5
        assert payload["trading_enabled"] is False
        assert payload["execution_enabled"] is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_dashboard_signal_forward_returns_waits_when_report_missing(tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), build_handler(
        status_path=tmp_path / "no-status.json", index_path=tmp_path / "index.html",
        signal_forward_returns_path=tmp_path / "missing-signal-report.json",
    ))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urlopen(f"http://127.0.0.1:{server.server_port}/api/signal-forward-returns") as response:
            payload = json.loads(response.read().decode("utf-8"))
        assert payload["status"] == "WAITING"
        assert payload["execution_enabled"] is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_dashboard_serves_read_only_signal_cost_sensitivity(tmp_path):
    report_path = tmp_path / "signal-cost.json"
    report = {
        "status": "HEALTHY", "trading_enabled": False, "execution_enabled": False,
        "horizons": {"12": {"raw": {"base": {
            "non_overlapping_oos": {"events": 10, "mean_net_return_pct": -0.15}
        }}}},
    }
    report_path.write_text(json.dumps(report), encoding="utf-8")
    server = ThreadingHTTPServer(( "127.0.0.1", 0), build_handler(
        status_path=tmp_path / "no-status.json", index_path=tmp_path / "index.html",
        signal_cost_sensitivity_path=report_path,
    ))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urlopen(f"http://127.0.0.1:{server.server_port}/api/signal-cost-sensitivity") as response:
            payload = json.loads(response.read().decode("utf-8"))
        assert payload["status"] == "HEALTHY"
        assert payload["signal_cost_sensitivity"]["horizons"]["12"]["raw"]["base"]["non_overlapping_oos"]["events"] == 10
        assert payload["trading_enabled"] is False
        assert payload["execution_enabled"] is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_dashboard_serves_read_only_signal_advisory_and_fails_closed(tmp_path):
    diag_path = tmp_path / "feature-diagnostics.json"
    fric_path = tmp_path / "execution-friction.json"
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        build_handler(
            status_path=tmp_path / "no-status.json",
            index_path=tmp_path / "index.html",
            feature_diagnostics_path=diag_path,
            execution_friction_path=fric_path,
        ),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/api/signal-advisory"
        with urlopen(url) as response:
            missing = json.loads(response.read().decode("utf-8"))
            assert response.status == 200
            assert response.headers["Cache-Control"] == "no-store, max-age=0"
        assert missing["available"] is False
        assert missing["status"] == "NOT_AVAILABLE"
        assert missing["advisory_only"] is True
        assert missing["live_trading_authorized"] is False
        assert missing["execution_enabled"] is False

        diag_path.write_text(json.dumps({
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "trading_enabled": False,
            "execution_enabled": False,
            "assumptions": {"approx_round_trip_cost_pct": 0.30, "holdout_folds": [4, 5]},
            "baseline": {
                "holdout_non_overlapping": {
                    "events": 824,
                    "mean_gross_return_pct": 0.1168,
                    "mean_net_return_pct": -0.1830,
                },
                "holdout_bootstrap": {"ci95_low_pct": -0.3930, "ci95_high_pct": 0.0601},
            },
            "locked_hypotheses_holdout": [
                {"id": "H1", "verdict": "REJECTED", "holdout_p_positive_holm": 1.0, "holdout_positive_folds": 0},
            ],
        }), encoding="utf-8")
        fric_path.write_text(json.dumps({
            "delay_bootstrap": [
                {"non_overlapping": {"mean_net_return_pct": -0.20}, "ci95_low_pct": -0.35},
            ],
        }), encoding="utf-8")

        with urlopen(url) as response:
            payload = json.loads(response.read().decode("utf-8"))
            assert response.status == 200
        assert payload["available"] is True
        assert payload["status"] == "HEALTHY"
        assert payload["advisory_only"] is True
        assert payload["live_trading_authorized"] is False
        assert payload["execution_enabled"] is False
        assert payload["signal_quality"]["quality_tier"] == "ELEVATED_RISK"
        assert "COST_HURDLE_GAP" in payload["signal_quality"]["risk_warning_codes"]
        assert payload["promotion_readiness"]["status"] == "NOT_READY_FOR_PROMOTION"
        assert payload["validated_hypothesis_count"] == 0
        assert payload["tested_hypothesis_count"] == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_dashboard_index_html_wires_read_only_signal_advisory_card():
    from app.dashboard_server import INDEX_PATH

    html = INDEX_PATH.read_text(encoding="utf-8")
    assert 'id="signalAdvisoryCard"' in html
    assert 'id="signalAdvisoryQualityTier"' in html
    assert 'id="signalAdvisoryPromotionChecks"' in html
    assert 'id="signalAdvisoryWarnings"' in html
    assert 'fetch("/api/signal-advisory"' in html
    assert "refreshSignalAdvisory();" in html
