"""
Phase 4: regression tests for the read-only research gate module.

Covers the strict research/decision boundary (no trading/risk/strategy
imports), the fail-closed OHLCV data quality gate, the post-warmup
walk-forward row-count block, and an end-to-end read-only CLI run against
the isolated test database.
"""

import ast
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

import app.analysis.research_gate as research_gate_module
from app.analysis.research_gate import (
    DataQualityConfig,
    run_batch_research_gate,
    run_research_gate,
    validate_ohlcv_frame,
)
from app.analysis.walk_forward import WalkForwardConfig

PROJECT_ROOT = Path(__file__).resolve().parents[1]

TS = datetime(2026, 1, 1, tzinfo=timezone.utc)


def make_frame(rows):
    """Build an OHLCV frame from ``rows`` of (open, high, low, close)."""
    timestamps = [TS + timedelta(minutes=i) for i in range(len(rows))]
    return pd.DataFrame(
        [
            {
                "timestamp": ts,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": 100.0,
            }
            for ts, (o, h, l, c) in zip(timestamps, rows)
        ]
    )


def valid_rows(count, base=100.0):
    """
    A deterministic, structurally valid series with mild oscillation.

    A strictly monotonic uptrend makes RSI's average loss zero (NaN RSI
    for every row), so the series alternates small up/down moves while
    keeping OHLC geometry valid and timestamps gap-free.
    """
    rows = []
    price = base
    for i in range(count):
        if i % 4 == 3:
            price -= 0.3
        else:
            price += 0.1
        rows.append((price, price + 1.0, price - 1.0, price))
    return rows


# ---------------------------------------------------------------------------
# 1. Research/decision import boundary
# ---------------------------------------------------------------------------


def test_research_gate_module_has_no_trading_or_risk_imports():
    source_path = PROJECT_ROOT / "app" / "analysis" / "research_gate.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))

    forbidden_prefixes = ("app.trading", "app.risk", "app.strategy")
    forbidden_names = {"trading", "risk", "strategy"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden_prefixes), (
                    f"forbidden import: {alias.name}"
                )
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            assert not module.startswith(forbidden_prefixes), (
                f"forbidden import: from {module} import ..."
            )
            assert module.split(".")[0] not in forbidden_names

        # Attribute access must not smuggle in forbidden modules either:
        # e.g. `import app` then `app.trading.something`.
        if isinstance(node, ast.Attribute):
            value = node.value
            if isinstance(value, ast.Name) and value.id == "app":
                assert node.attr not in {"trading", "risk", "strategy"}, (
                    f"forbidden attribute access: app.{node.attr}"
                )

        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id == "__import__":
                pytest.fail("__import__ is not allowed in the research gate module")


def test_research_gate_module_imports_are_boundaried_at_runtime():
    """
    Belt-and-braces runtime check: the imported module's dependency set
    must not contain app.trading / app.risk / app.strategy modules.
    """
    import sys

    loaded = [
        name
        for name in sys.modules
        if name.startswith(("app.trading", "app.risk", "app.strategy"))
    ]
    assert not [name for name in loaded if "research_gate" in name]


# ---------------------------------------------------------------------------
# 2. Fail-closed data quality gate
# ---------------------------------------------------------------------------


def test_validate_ohlcv_frame_rejects_corrupt_series():
    symbol = "BTCUSDT"
    timeframe = "1m"
    base_config = DataQualityConfig()

    # Duplicate timestamps.
    frame = make_frame(valid_rows(90))
    frame = pd.concat([frame, frame.iloc[[-1]]], ignore_index=True)
    _, report = validate_ohlcv_frame(
        frame, symbol=symbol, timeframe=timeframe, config=base_config
    )
    assert report.passed is False
    assert report.duplicate_timestamps >= 1
    assert any("duplicate timestamp" in issue for issue in report.issues)

    # Out-of-order timestamps.
    frame = make_frame(valid_rows(90))
    shuffled = pd.concat(
        [frame.iloc[:45], frame.iloc[45:].sort_values("timestamp", ascending=False)],
        ignore_index=True,
    )
    _, report = validate_ohlcv_frame(
        shuffled, symbol=symbol, timeframe=timeframe, config=base_config
    )
    assert report.passed is False
    assert report.out_of_order_timestamps >= 1
    assert any("out-of-order" in issue for issue in report.issues)

    # Invalid OHLC geometry: high < close.
    rows = valid_rows(90)
    rows[10] = (100.0, 90.0, 89.0, 95.0)  # high < close
    _, report = validate_ohlcv_frame(
        make_frame(rows), symbol=symbol, timeframe=timeframe, config=base_config
    )
    assert report.passed is False
    assert report.invalid_ohlc_bars >= 1
    assert any("OHLC" in issue for issue in report.issues)

    # Invalid OHLC geometry: low > open.
    rows = valid_rows(90)
    rows[10] = (100.0, 101.0, 105.0, 100.0)  # low > open
    _, report = validate_ohlcv_frame(
        make_frame(rows), symbol=symbol, timeframe=timeframe, config=base_config
    )
    assert report.passed is False
    assert report.invalid_ohlc_bars >= 1

    # Non-positive price: close <= 0.
    rows = valid_rows(90)
    rows[20] = (1.0, 2.0, 0.5, 0.0)
    _, report = validate_ohlcv_frame(
        make_frame(rows), symbol=symbol, timeframe=timeframe, config=base_config
    )
    assert report.passed is False
    assert report.non_positive_price_bars >= 1
    assert any("non-positive" in issue for issue in report.issues)

    # Excessive timestamp gap ratio.
    rows = valid_rows(90)
    frame = make_frame(rows).copy()
    timestamps = list(frame["timestamp"])
    for idx in range(1, 15):
        timestamps[idx] = timestamps[idx - 1] + timedelta(minutes=120)
    frame["timestamp"] = timestamps

    _, report = validate_ohlcv_frame(
        frame, symbol=symbol, timeframe=timeframe, config=base_config
    )
    assert report.passed is False
    assert report.gap_ratio > 0.05
    assert any("gap ratio" in issue for issue in report.issues)

    # Sanity: the clean baseline passes.
    _, clean_report = validate_ohlcv_frame(
        make_frame(valid_rows(90)), symbol=symbol, timeframe=timeframe
    )
    assert clean_report.passed is True


# ---------------------------------------------------------------------------
# 3. Post-warmup walk-forward row-count block
# ---------------------------------------------------------------------------


def test_run_research_gate_blocks_when_post_warmup_rows_insufficient():
    """
    85 valid rows - 49 warm-up rows = 36 featured rows, below the
    WalkForwardConfig(train=60, test=20) requirement of 80.
    """
    frame = make_frame(valid_rows(85))
    assert len(frame) == 85

    outcome = run_research_gate(
        symbol="BTCUSDT",
        timeframe="1m",
        raw_frame=frame,
        walk_forward_config=WalkForwardConfig(
            train_bars=60,
            test_bars=20,
            step_bars=20,
        ),
        evaluation_time=TS,
    )

    assert outcome.approved is False
    assert outcome.data_quality.passed is False
    assert any("post-warmup rows" in issue for issue in outcome.data_quality.issues)
    assert outcome.batch_result is None
    assert outcome.deployment_decision is None


# ---------------------------------------------------------------------------
# 4. End-to-end gate + read-only CLI on the isolated test database
# ---------------------------------------------------------------------------


def test_run_research_gate_end_to_end_hold_and_cli_json(tmp_path, monkeypatch, capsys):
    import sqlite3

    from app.database import connection as connection_module

    isolated_path = tmp_path / "research_gate_fresh.db"
    monkeypatch.setattr(connection_module, "DATABASE_PATH", isolated_path)
    monkeypatch.setattr(connection_module, "DATA_DIR", tmp_path)

    # Seed the isolated database with 160 deterministic bars so the CLI
    # (which loads from SQLite) has a valid dataset.
    from app.database.models import (
        save_candle,
        initialize_database,
        initialize_candle_database,
    )

    initialize_database()
    initialize_candle_database()

    rows = valid_rows(160, base=100.0)
    for i, (o, h, l, c) in enumerate(rows):
        save_candle(
            type(
                "Candle",
                (),
                {
                    "symbol": "BTCUSDT",
                    "timeframe": "1m",
                    "open": o,
                    "high": h,
                    "low": l,
                    "close": c,
                    "volume": 100.0,
                    "timestamp": TS + timedelta(minutes=i),
                },
            )()
        )

    # Capture the trading-table surface before the gate runs.
    def table_state():
        raw = sqlite3.connect(str(isolated_path))
        raw.row_factory = sqlite3.Row
        try:
            names = {
                row["name"]
                for row in raw.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            counts = {}
            for table in ("paper_account", "positions", "trade_journal"):
                if table in names:
                    counts[table] = raw.execute(
                        f"SELECT COUNT(*) AS n FROM {table}"
                    ).fetchone()["n"]
            return names, counts
        finally:
            raw.close()

    names_before, counts_before = table_state()
    assert "paper_account" not in names_before
    assert "positions" not in names_before
    assert "trade_journal" not in names_before

    # End-to-end in-process gate run on the same frame.
    frame = make_frame(rows)
    outcome = run_research_gate(
        symbol="BTCUSDT",
        timeframe="1m",
        raw_frame=frame,
        evaluation_time=TS,
    )

    payload = outcome.to_dict()
    assert json.dumps(payload, allow_nan=False) is not None
    assert payload["data_quality"]["passed"] is True

    # CLI against the isolated SQLite database.
    exit_code = research_gate_module.main(
        ["--symbol", "BTCUSDT", "--json", "--strict-exit"]
    )
    captured = capsys.readouterr()

    assert exit_code in (0, 2)
    cli_payload = json.loads(captured.out)
    assert cli_payload["data_quality"]["symbol"] == "BTCUSDT"
    assert "deployment_decision" in cli_payload

    # Read-only invariant: no trading tables created or mutated.
    names_after, counts_after = table_state()
    assert "paper_account" not in names_after
    assert "positions" not in names_after
    assert "trade_journal" not in names_after
    assert counts_after == counts_before


# ---------------------------------------------------------------------------
# 5. Phase 5 P3: multi-symbol & multi-timeframe batch screening
# ---------------------------------------------------------------------------


def test_run_batch_research_gate_evaluates_multiple_symbols_and_timeframes():
    corrupt = make_frame(valid_rows(160, base=300.0))
    corrupt = pd.concat([corrupt, corrupt.iloc[[-1]]], ignore_index=True)

    raw_frames = {
        ("BTCUSDT", "1m"): make_frame(valid_rows(160, base=100.0)),
        ("BTCUSDT", "5m"): make_frame(valid_rows(160, base=200.0)),
        ("ETHUSDT", "1m"): make_frame(valid_rows(160, base=50.0)),
        ("ETHUSDT", "5m"): corrupt,
    }

    batch = run_batch_research_gate(
        symbols=["BTCUSDT", "ETHUSDT"],
        timeframes=["1m", "5m"],
        raw_frames=raw_frames,
        evaluation_time=TS,
    )

    assert batch.total_runs == 4
    assert batch.quality_passed_count == 3
    assert [
        (item.data_quality.symbol, item.data_quality.timeframe)
        for item in batch.outcomes
    ] == [
        ("BTCUSDT", "1m"),
        ("BTCUSDT", "5m"),
        ("ETHUSDT", "1m"),
        ("ETHUSDT", "5m"),
    ]
    assert batch.evaluated_at == TS
    assert all(item.evaluated_at == TS for item in batch.outcomes)

    assert json.dumps(batch.to_dict(), allow_nan=False) is not None
    assert "DATA_BLOCKED" in batch.format_summary()


def test_run_batch_research_gate_rejects_invalid_inputs():
    with pytest.raises(TypeError):
        run_batch_research_gate(symbols="BTCUSDT")

    with pytest.raises(TypeError):
        run_batch_research_gate(symbols=["BTCUSDT"], timeframes="1m")

    with pytest.raises(ValueError):
        run_batch_research_gate(symbols=[])

    with pytest.raises(ValueError):
        run_batch_research_gate(symbols=["BTCUSDT"], timeframes=[])

    with pytest.raises(ValueError):
        run_batch_research_gate(symbols=["BTCUSDT", "  "])

    with pytest.raises(ValueError):
        run_batch_research_gate(symbols=["BTCUSDT"], timeframes=["99x"])


def test_cli_batch_mode_json_and_strict_exit(tmp_path, monkeypatch, capsys):
    import sqlite3

    from app.database import connection as connection_module
    from app.database.models import (
        initialize_candle_database,
        initialize_database,
        save_candle,
    )
    from app.market.models import Candle

    isolated_path = tmp_path / "research_gate_batch.db"
    monkeypatch.setattr(connection_module, "DATABASE_PATH", isolated_path)
    monkeypatch.setattr(connection_module, "DATA_DIR", tmp_path)

    initialize_database()
    initialize_candle_database()

    def table_names():
        raw = sqlite3.connect(str(isolated_path))
        raw.row_factory = sqlite3.Row
        try:
            return {
                row["name"]
                for row in raw.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        finally:
            raw.close()

    trading_tables = {"paper_account", "positions", "trade_journal"}
    names_before = table_names()
    assert not (names_before & trading_tables)

    # Valid BTCUSDT 1m candles; ETHUSDT 1m intentionally missing.
    for i, (o, h, l, c) in enumerate(valid_rows(160, base=100.0)):
        save_candle(
            Candle(
                symbol="BTCUSDT",
                timeframe="1m",
                open=o,
                high=h,
                low=l,
                close=c,
                volume=100.0,
                timestamp=TS + timedelta(minutes=i),
            )
        )

    exit_code = research_gate_module.main(
        [
            "--symbols",
            "BTCUSDT",
            "ETHUSDT",
            "--timeframes",
            "1m",
            "--json",
            "--strict-exit",
        ]
    )
    captured = capsys.readouterr()

    assert exit_code == 2

    payload = json.loads(captured.out)
    assert payload["summary"]["total_runs"] == 2
    assert payload["summary"]["quality_passed"] == 1
    assert [
        outcome["data_quality"]["symbol"] for outcome in payload["outcomes"]
    ] == ["BTCUSDT", "ETHUSDT"]

    names_after = table_names()
    assert not (names_after & trading_tables)
    assert names_after == names_before
