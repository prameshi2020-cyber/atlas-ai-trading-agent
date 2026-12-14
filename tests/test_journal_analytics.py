from __future__ import annotations

import ast
import json
from pathlib import Path

import pandas as pd
import pytest

from app.analysis.journal_analytics import (
    _load_trade_records,
    build_journal_analytics_report,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]

TRADES = [
    {
        "symbol": "BTCUSDT",
        "side": "LONG",
        "quantity": 0.1,
        "entry_price": 50000.0,
        "exit_price": 52000.0,
        "pnl": 190.0,
        "fee": 10.0,
        "exit_reason": "take_profit",
        "status": "closed",
    },
    {
        "symbol": "BTCUSDT",
        "side": "LONG",
        "quantity": 0.1,
        "entry_price": 52000.0,
        "exit_price": 50500.0,
        "pnl": -160.0,
        "fee": 10.0,
        "exit_reason": "stop_loss",
        "status": "closed",
    },
    {
        "symbol": "XAUUSD",
        "side": "LONG",
        "quantity": 1.0,
        "entry_price": 2400.0,
        "exit_price": 2450.0,
        "pnl": 40.0,
        "fee": 10.0,
        "exit_reason": "take_profit",
        "status": "closed",
    },
    {
        "symbol": "EURUSD",
        "side": "SHORT",
        "quantity": 10000.0,
        "entry_price": 1.10,
        "exit_price": 1.095,
        "pnl": 50.0,
        "fee": 5.0,
        "exit_reason": "take_profit",
        "status": "closed",
    },
    {
        "symbol": "EURUSD",
        "side": "SHORT",
        "quantity": 10000.0,
        "entry_price": 1.10,
        "exit_price": 1.10,
        "pnl": 0.0,
        "fee": 5.0,
        "exit_reason": "manual_flat",
        "status": "closed",
    },
]


def test_journal_analytics_ast_import_boundary() -> None:
    source = (PROJECT_ROOT / "app/analysis/journal_analytics.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)
    forbidden = (
        "app.trading",
        "app.risk",
        "app.strategy",
        "requests",
        "httpx",
        "aiohttp",
        "ccxt",
        "socket",
        "urllib.request",
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden), (
                    f"forbidden import {alias.name}"
                )
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(forbidden), (
                f"forbidden import from {node.module}"
            )


def _write_csv(tmp_path: Path) -> Path:
    csv_path = tmp_path / "trades.csv"
    pd.DataFrame(TRADES).to_csv(csv_path, index=False)
    return csv_path


def test_journal_analytics_metrics_from_csv(tmp_path: Path) -> None:
    csv_path = _write_csv(tmp_path)
    records, source = _load_trade_records(csv_path)
    report = build_journal_analytics_report(
        records, initial_capital=10_000.0, source_file=source
    )

    s = report.summary
    assert s.total_closed_trades == 5
    assert s.win_count == 3
    assert s.loss_count == 1
    assert s.breakeven_count == 1
    assert s.win_rate_pct == pytest.approx(60.0)
    assert s.gross_profit == pytest.approx(190.0 + 40.0 + 50.0)
    assert s.gross_loss == pytest.approx(160.0)
    assert s.net_pnl == pytest.approx(120.0)
    assert s.total_fees == pytest.approx(40.0)
    assert s.profit_factor == pytest.approx(280.0 / 160.0)
    assert s.expectancy_per_trade == pytest.approx(120.0 / 5.0)
    assert s.max_consecutive_losses == 1
    assert s.final_equity == pytest.approx(10_000.0 + 120.0)
    assert s.max_drawdown_pct >= 0.0

    by_symbol = {b.key: b for b in report.by_symbol}
    assert set(by_symbol) == {"BTCUSDT", "XAUUSD", "EURUSD"}
    assert by_symbol["BTCUSDT"].trade_count == 2
    assert by_symbol["EURUSD"].trade_count == 2

    by_reason = {b.key: b for b in report.by_exit_reason}
    assert by_reason["take_profit"].trade_count == 3

    md = report.format_markdown()
    assert "# ATLAS Trade Journal Analytics" in md
    assert "BTCUSDT" in md
    parsed = json.loads(json.dumps(report.to_dict(), allow_nan=False))
    assert parsed["advisory_only"] is True


def test_journal_analytics_json_export_and_profit_factor_none(
    tmp_path: Path, capsys
) -> None:
    """All-win journal: gross loss == 0 -> profit_factor None (strict-JSON safe)."""
    from app.analysis.journal_analytics import main as cli_main

    all_win = [
        dict(t, pnl=abs(t["pnl"]) if t["pnl"] != 0 else 25.0)
        for t in TRADES
        if t["pnl"] != 0
    ]
    all_win.append({**TRADES[4], "pnl": 0.0})  # keep breakeven row; still zero losses

    json_path = tmp_path / "trades.json"
    json_path.write_text(json.dumps({"trades": all_win}), encoding="utf-8")

    argv = [
        "--trades-file",
        str(json_path),
        "--initial-capital",
        "20000.0",
        "--format",
        "json",
    ]
    assert cli_main(argv) == 0
    payload = json.loads(capsys.readouterr().out)
    parsed = json.loads(json.dumps(payload, allow_nan=False))
    s = parsed["summary"]
    assert s["gross_loss"] == 0.0
    assert s["profit_factor"] is None
    assert s["loss_count"] == 0


def test_journal_analytics_cli_csv_end_to_end(tmp_path: Path, capsys) -> None:
    from app.analysis.journal_analytics import main as cli_main

    csv_path = _write_csv(tmp_path)
    argv = ["--trades-file", str(csv_path), "--format", "markdown"]
    assert cli_main(argv) == 0
    md = capsys.readouterr().out
    assert "Trade Journal Analytics" in md
    assert "XAUUSD" in md


def test_journal_analytics_cli_fail_closed(tmp_path: Path) -> None:
    from app.analysis.journal_analytics import main as cli_main

    csv_path = _write_csv(tmp_path)

    # Database-suffixed input refused.
    db_in = tmp_path / "trades.db"
    db_in.write_bytes(b"")
    with pytest.raises(ValueError, match="database"):
        cli_main(["--trades-file", str(db_in)])

    # Database-suffixed output refused.
    with pytest.raises(ValueError, match="database"):
        cli_main(
            ["--trades-file", str(csv_path), "--output", str(tmp_path / "out.sqlite")]
        )

    # Non-positive initial capital refused.
    with pytest.raises(ValueError, match="initial_capital"):
        cli_main(["--trades-file", str(csv_path), "--initial-capital", "0"])

    with pytest.raises(ValueError, match="initial_capital"):
        build_journal_analytics_report(list(TRADES), initial_capital=-500.0)

    # Empty trade set refused.
    empty_csv = tmp_path / "empty.csv"
    pd.DataFrame(
        columns=["symbol", "side", "quantity", "entry_price", "exit_price", "pnl"]
    ).to_csv(empty_csv, index=False)
    with pytest.raises(ValueError, match="zero closed trades"):
        cli_main(["--trades-file", str(empty_csv)])

    with pytest.raises(ValueError, match="zero closed trades"):
        build_journal_analytics_report([])

    # Missing file refused.
    with pytest.raises(FileNotFoundError):
        cli_main(["--trades-file", str(tmp_path / "missing.csv")])
