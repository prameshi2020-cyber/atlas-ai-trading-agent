"""Local, read-only HTTP dashboard for ATLAS diagnostics and paper portfolio."""

from __future__ import annotations

import argparse
import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from app.database.connection import DATABASE_PATH
from app.dashboard_data import (
    EXECUTION_FRICTION_REPORT_PATH,
    FEATURE_DIAGNOSTICS_REPORT_PATH,
    read_market_candles,
    read_market_overview,
    read_market_symbols,
    read_paper_portfolio,
    read_risk_strategy_overview,
    read_research_status,
    read_signal_advisory_status,
    read_phase_h_report,
    PHASE_H_REPORT_PATH,
)
from app.market.status_store import DEFAULT_MARKET_STATUS_PATH, read_market_status
from app.knowledge import search_knowledge
from app.dashboard_derivatives import DEFAULT_DERIVATIVES_PATH, read_derivatives_intelligence
from app.dashboard_cross_exchange import DEFAULT_CROSS_EXCHANGE_PATH, read_cross_exchange
from app.dashboard_regime import read_market_regime


DASHBOARD_ROOT = Path(__file__).resolve().parents[1] / "dashboard"
INDEX_PATH = DASHBOARD_ROOT / "index.html"


def build_handler(
    *,
    status_path: str | Path = DEFAULT_MARKET_STATUS_PATH,
    index_path: str | Path = INDEX_PATH,
    database_path: str | Path = DATABASE_PATH,
    derivatives_path: str | Path = DEFAULT_DERIVATIVES_PATH,
    cross_exchange_path: str | Path = DEFAULT_CROSS_EXCHANGE_PATH,
    regime_backtest_path: str | Path | None = None,
    portfolio_simulator_path: str | Path | None = None,
    trade_diagnostics_path: str | Path | None = None,
    entry_filter_experiments_path: str | Path | None = None,
    entry_quality_path: str | Path | None = None,
    exit_policy_experiments_path: str | Path | None = None,
    signal_forward_returns_path: str | Path | None = None,
    signal_cost_sensitivity_path: str | Path | None = None,
    feature_diagnostics_path: str | Path | None = None,
    execution_friction_path: str | Path | None = None,
    phase_h_report_path: str | Path | None = None,
):
    status_file = Path(status_path)
    regime_backtest_file = (
        Path(regime_backtest_path)
        if regime_backtest_path is not None
        else Path(__file__).resolve().parents[1] / "reports" / "research" / "regime_backtest_latest.json"
    )
    portfolio_simulator_file = (
        Path(portfolio_simulator_path)
        if portfolio_simulator_path is not None
        else Path(__file__).resolve().parents[1] / "reports" / "research" / "portfolio_simulator_latest.json"
    )
    trade_diagnostics_file = (
        Path(trade_diagnostics_path) if trade_diagnostics_path is not None
        else Path(__file__).resolve().parents[1] / "reports" / "research" / "trade_diagnostics_latest.json"
    )
    entry_filter_experiments_file = (
        Path(entry_filter_experiments_path) if entry_filter_experiments_path is not None
        else Path(__file__).resolve().parents[1] / "reports" / "research" / "entry_filter_experiments_latest.json"
    )
    entry_quality_file = (
        Path(entry_quality_path) if entry_quality_path is not None
        else Path(__file__).resolve().parents[1] / "reports" / "research" / "entry_quality_latest.json"
    )
    exit_policy_experiments_file = (
        Path(exit_policy_experiments_path) if exit_policy_experiments_path is not None
        else Path(__file__).resolve().parents[1] / "reports" / "research" / "exit_policy_experiments_latest.json"
    )
    signal_forward_returns_file = (
        Path(signal_forward_returns_path) if signal_forward_returns_path is not None
        else Path(__file__).resolve().parents[1] / "reports" / "research" / "signal_forward_returns_latest.json"
    )
    signal_cost_sensitivity_file = (
        Path(signal_cost_sensitivity_path) if signal_cost_sensitivity_path is not None
        else Path(__file__).resolve().parents[1] / "reports" / "research" / "signal_cost_sensitivity_latest.json"
    )
    feature_diagnostics_file = (
        Path(feature_diagnostics_path) if feature_diagnostics_path is not None
        else FEATURE_DIAGNOSTICS_REPORT_PATH
    )
    execution_friction_file = (
        Path(execution_friction_path) if execution_friction_path is not None
        else EXECUTION_FRICTION_REPORT_PATH
    )
    index_file = Path(index_path)
    derivatives_file = Path(derivatives_path)
    cross_exchange_file = Path(cross_exchange_path)
    phase_h_file = Path(phase_h_report_path) if phase_h_report_path is not None else PHASE_H_REPORT_PATH

    class DashboardHandler(BaseHTTPRequestHandler):
        server_version = "ATLAS-ReadOnly-Dashboard/1.1"

        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, max-age=0")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(
                payload,
                ensure_ascii=False,
                allow_nan=False,
            ).encode("utf-8")
            self._send(status, "application/json; charset=utf-8", body)

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            route = parsed.path
            query = parse_qs(parsed.query)

            if route == "/":
                try:
                    body = index_file.read_bytes()
                except OSError:
                    self._send(500, "text/plain; charset=utf-8", b"Dashboard UI is missing.")
                    return
                self._send(200, "text/html; charset=utf-8", body)
                return

            if route == "/api/market-feed":
                feed_status_path = Path(__file__).resolve().parents[1] / "data" / "market_feed_status.json"
                try:
                    payload = json.loads(feed_status_path.read_text(encoding="utf-8"))
                    if not isinstance(payload, dict):
                        raise ValueError("invalid feed status")
                    self._send_json(200, payload)
                except FileNotFoundError:
                    self._send_json(200, {"status": "WAITING", "pairs": [], "errors": {}, "message": "Standalone market feed has not started yet.", "trading_enabled": False})
                except (OSError, ValueError, json.JSONDecodeError):
                    self._send_json(503, {"status": "UNAVAILABLE", "pairs": [], "errors": {"feed": "status file is unreadable"}, "trading_enabled": False})
                return

            if route == "/api/market-status":
                payload: dict[str, Any] | None = read_market_status(status_file)
                if payload is None:
                    payload = {
                        "status": "WAITING",
                        "healthy": False,
                        "message": "No market collection snapshot is available yet.",
                    }
                self._send_json(200, payload)
                return

            if route == "/api/market-symbols":
                try:
                    self._send_json(200, read_market_symbols(database_path))
                except sqlite3.Error:
                    self._send_json(503, {"available": False, "symbols": [], "timeframes": []})
                return

            if route == "/api/market-overview":
                try:
                    self._send_json(200, read_market_overview(database_path))
                except sqlite3.Error:
                    self._send_json(503, {"available": False, "symbols": []})
                return

            if route == "/api/market-data":
                symbol = query.get("symbol", [""])[0]
                timeframe = query.get("timeframe", ["1m"])[0]
                raw_limit = query.get("limit", ["120"])[0]
                try:
                    limit = int(raw_limit)
                    payload = read_market_candles(
                        symbol=symbol,
                        timeframe=timeframe,
                        limit=limit,
                        database_path=database_path,
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                except sqlite3.Error:
                    self._send_json(503, {"error": "Market database is unavailable."})
                    return
                self._send_json(200, payload)
                return

            if route == "/api/portfolio":
                try:
                    self._send_json(200, read_paper_portfolio(database_path))
                except sqlite3.Error:
                    self._send_json(503, {
                        "status": "UNAVAILABLE",
                        "positions": [],
                        "message": "Paper portfolio database is unavailable.",
                    })
                return

            if route == "/api/risk-strategy":
                try:
                    self._send_json(200, read_risk_strategy_overview(database_path))
                except sqlite3.Error:
                    self._send_json(503, {
                        "status": "UNAVAILABLE",
                        "available": False,
                        "message": "Risk and strategy history is unavailable.",
                    })
                return

            if route == "/api/derivatives-intelligence":
                self._send_json(200, read_derivatives_intelligence(derivatives_file))
                return

            if route == "/api/cross-exchange":
                self._send_json(200, read_cross_exchange(cross_exchange_file))
                return

            if route == "/api/market-regime":
                symbol = query.get("symbol", ["BTCUSDT"])[0]
                timeframe = query.get("timeframe", ["1h"])[0]
                try:
                    payload = read_market_regime(
                        symbol=symbol,
                        timeframe=timeframe,
                        database_path=database_path,
                        derivatives_path=derivatives_file,
                        cross_exchange_path=cross_exchange_file,
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                except sqlite3.Error:
                    self._send_json(503, {"status": "UNAVAILABLE", "available": False,
                                          "warnings": ["Market regime data is unavailable."]})
                    return
                self._send_json(200, payload)
                return

            if route == "/api/regime-backtest":
                try:
                    payload = json.loads(regime_backtest_file.read_text(encoding="utf-8"))
                    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
                        raise ValueError("invalid regime backtest report")
                    self._send_json(200, payload)
                except FileNotFoundError:
                    self._send_json(200, {
                        "status": "WAITING", "pairs": [],
                        "message": "No historical regime backtest report has been generated yet.",
                        "trading_enabled": False,
                    })
                except (OSError, ValueError, json.JSONDecodeError):
                    self._send_json(503, {
                        "status": "UNAVAILABLE", "pairs": [],
                        "message": "The latest regime backtest report is unreadable.",
                        "trading_enabled": False,
                    })
                return

            if route == "/api/portfolio-simulator":
                try:
                    payload = json.loads(portfolio_simulator_file.read_text(encoding="utf-8"))
                    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
                        raise ValueError("invalid portfolio simulator report")
                    # The dashboard needs summary metrics only; keep large trade/equity arrays in the report file.
                    summary = {key: value for key, value in payload.items() if key not in {"equity_curve", "trades"}}
                    self._send_json(200, summary)
                except FileNotFoundError:
                    self._send_json(200, {"status": "WAITING", "metrics": {}, "message": "No concurrent portfolio simulation report has been generated yet.", "trading_enabled": False, "execution_enabled": False})
                except (OSError, ValueError, json.JSONDecodeError):
                    self._send_json(503, {"status": "UNAVAILABLE", "metrics": {}, "message": "The latest portfolio simulation report is unreadable.", "trading_enabled": False, "execution_enabled": False})
                return

            if route == "/api/trade-diagnostics":
                try:
                    diagnostics = json.loads(trade_diagnostics_file.read_text(encoding="utf-8"))
                    entry_quality = json.loads(entry_quality_file.read_text(encoding="utf-8"))
                    experiments = json.loads(entry_filter_experiments_file.read_text(encoding="utf-8"))
                    exit_policy_experiments = json.loads(exit_policy_experiments_file.read_text(encoding="utf-8"))
                    if not isinstance(diagnostics, dict) or diagnostics.get("status") != "HEALTHY":
                        raise ValueError("invalid trade diagnostics report")
                    if not isinstance(entry_quality, dict) or entry_quality.get("status") != "HEALTHY":
                        raise ValueError("invalid entry quality report")
                    if not isinstance(experiments, dict) or experiments.get("status") != "HEALTHY":
                        raise ValueError("invalid entry filter experiment report")
                    if not isinstance(exit_policy_experiments, dict) or exit_policy_experiments.get("status") != "HEALTHY":
                        raise ValueError("invalid exit policy experiment report")
                    diagnostics = {key: value for key, value in diagnostics.items() if key != "trades"}
                    entry_quality = {key: value for key, value in entry_quality.items() if key != "trades"}
                    self._send_json(200, {"status": "HEALTHY", "trade_diagnostics": diagnostics,
                                          "entry_quality": entry_quality,
                                          "entry_filter_experiments": experiments,
                                          "exit_policy_experiments": exit_policy_experiments,
                                          "trading_enabled": False, "execution_enabled": False})
                except FileNotFoundError:
                    self._send_json(200, {"status": "WAITING", "message": "Trade diagnostics and filter experiments have not both been generated yet.", "trading_enabled": False, "execution_enabled": False})
                except (OSError, ValueError, json.JSONDecodeError):
                    self._send_json(503, {"status": "UNAVAILABLE", "message": "The latest research diagnostics are unreadable or incomplete.", "trading_enabled": False, "execution_enabled": False})
                return

            if route == "/api/signal-forward-returns":
                try:
                    report = json.loads(signal_forward_returns_file.read_text(encoding="utf-8"))
                    if not isinstance(report, dict) or report.get("status") != "HEALTHY":
                        raise ValueError("invalid signal forward-return report")
                    if report.get("execution_enabled") is not False or report.get("trading_enabled") is not False:
                        raise ValueError("research report must explicitly disable execution")
                    self._send_json(200, {"status": "HEALTHY", "signal_forward_returns": report,
                                          "trading_enabled": False, "execution_enabled": False})
                except FileNotFoundError:
                    self._send_json(200, {"status": "WAITING", "message": "Signal forward-return research has not been generated yet.",
                                          "trading_enabled": False, "execution_enabled": False})
                except (OSError, ValueError, json.JSONDecodeError):
                    self._send_json(503, {"status": "UNAVAILABLE", "message": "The signal forward-return research report is unreadable or unsafe.",
                                          "trading_enabled": False, "execution_enabled": False})
                return

            if route == "/api/signal-cost-sensitivity":
                try:
                    report = json.loads(signal_cost_sensitivity_file.read_text(encoding="utf-8"))
                    if not isinstance(report, dict) or report.get("status") != "HEALTHY":
                        raise ValueError("invalid signal cost-sensitivity report")
                    if report.get("execution_enabled") is not False or report.get("trading_enabled") is not False:
                        raise ValueError("research report must explicitly disable execution")
                    self._send_json(200, {"status": "HEALTHY", "signal_cost_sensitivity": report,
                                          "trading_enabled": False, "execution_enabled": False})
                except FileNotFoundError:
                    self._send_json(200, {"status": "WAITING", "message": "Signal cost-sensitivity report has not been generated yet.",
                                          "trading_enabled": False, "execution_enabled": False})
                except (OSError, ValueError, json.JSONDecodeError):
                    self._send_json(503, {"status": "UNAVAILABLE", "message": "The signal cost-sensitivity report is unreadable or unsafe.",
                                          "trading_enabled": False, "execution_enabled": False})
                return

            if route == "/api/signal-advisory":
                try:
                    self._send_json(
                        200,
                        read_signal_advisory_status(
                            diagnostics_path=feature_diagnostics_file,
                            friction_path=execution_friction_file,
                        ),
                    )
                except (OSError, ValueError):
                    self._send_json(
                        503,
                        {
                            "available": False,
                            "status": "UNAVAILABLE",
                            "advisory_only": True,
                            "live_trading_authorized": False,
                            "execution_enabled": False,
                            "warnings": ["Signal advisory diagnostics are unavailable."],
                        },
                    )
                return

            if route == "/api/research-status":
                try:
                    self._send_json(200, read_research_status())
                except (OSError, ValueError):
                    self._send_json(503, {"available": False, "status": "UNAVAILABLE", "assets": [], "warnings": ["Research report is unavailable."]})
                return

            if route == "/api/phase-h-report":
                self._send_json(200, read_phase_h_report(phase_h_file))
                return

            if route == "/api/knowledge":
                query_text = query.get("q", [""])[0][:160]
                try:
                    matches = search_knowledge(query_text, limit=8)
                    source_registry = json.loads(
                        (Path(__file__).resolve().parents[1] / "knowledge" / "sources.json").read_text(encoding="utf-8")
                    )
                    source_index = {item["id"]: item for item in source_registry.get("sources", [])}
                    payload = {
                        "available": True,
                        "query": query_text,
                        "results": matches,
                        "sources": [
                            source_index[source_id]
                            for item in matches
                            for source_id in item.get("sources", [])
                            if source_id in source_index
                        ],
                    }
                    self._send_json(200, payload)
                except (OSError, ValueError, json.JSONDecodeError):
                    self._send_json(503, {"available": False, "results": [], "message": "Knowledge registry is unavailable."})
                return

            self._send(404, "text/plain; charset=utf-8", b"Not found.")

        def log_message(self, fmt: str, *args: object) -> None:
            # Keep routine browser polling out of the console.
            return

    return DashboardHandler


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.dashboard_server",
        description="Serve the read-only ATLAS dashboard on localhost.",
    )
    parser.add_argument("--port", type=int, default=8765)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_cli_parser().parse_args(argv)
    if not 1024 <= args.port <= 65535:
        raise ValueError("--port must be between 1024 and 65535")

    server = ThreadingHTTPServer(
        ("127.0.0.1", args.port),
        build_handler(),
    )
    print(f"ATLAS read-only dashboard: http://127.0.0.1:{args.port}")
    print("This server is bound to localhost and exposes no trading controls.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard server stopped.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
