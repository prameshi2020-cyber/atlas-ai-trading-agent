import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from app.analysis.equity_curve import build_equity_curve_from_db, main

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# t1..t8: pnl +100,-50,-30,+80,-120,+40,+100,-10; fees chosen so the
# prior (t1-t5) total is 7.0 and the recent window (t6-t8) is 2.5.
TRADES = [
    ("t1", "BTCUSDT", "LONG", "2026-12-15T01:00:00+00:00", 100.0, 1.0),
    ("t2", "BTCUSDT", "LONG", "2026-12-15T02:00:00+00:00", -50.0, 1.5),
    ("t3", "ETHUSDT", "SHORT", "2026-12-15T03:00:00+00:00", -30.0, 1.5),
    ("t4", "ETHUSDT", "SHORT", "2026-12-15T04:00:00+00:00", 80.0, 2.0),
    ("t5", "BTCUSDT", "LONG", "2026-12-15T05:00:00+00:00", -120.0, 1.0),
    ("t6", "SOLUSDT", "LONG", "2026-12-15T06:00:00+00:00", 40.0, 0.5),
    ("t7", "SOLUSDT", "SHORT", "2026-12-15T07:00:00+00:00", 100.0, 1.0),
    ("t8", "BTCUSDT", "LONG", "2026-12-15T08:00:00+00:00", -10.0, 1.0),
]


def _zero_bucket() -> dict:
    return {
        "trades": 0,
        "wins": 0,
        "losses": 0,
        "win_rate": 0.0,
        "net_pnl": 0.0,
        "total_fees": 0.0,
        "gross_pnl": 0.0,
        "avg_pnl": 0.0,
        "avg_fee": 0.0,
    }


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS trade_journal (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id TEXT,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            quantity REAL NOT NULL,
            entry_price REAL NOT NULL,
            exit_price REAL NOT NULL,
            entry_time TEXT NOT NULL,
            exit_time TEXT NOT NULL,
            pnl REAL NOT NULL,
            fee REAL NOT NULL,
            status TEXT NOT NULL,
            exit_reason TEXT
        )
        """
    )


def _insert_trade(conn, trade_id, symbol, side, exit_time, pnl, fee, status="CLOSED"):
    conn.execute(
        """
        INSERT INTO trade_journal (
            trade_id, symbol, side, quantity, entry_price, exit_price,
            entry_time, exit_time, pnl, fee, status
        ) VALUES (?, ?, ?, 1.0, 100.0, 100.0, ?, ?, ?, ?, ?)
        """,
        (trade_id, symbol, side, exit_time, exit_time, pnl, fee, status),
    )


def _create_populated_db(path: Path) -> Path:
    conn = sqlite3.connect(str(path))
    try:
        _create_schema(conn)
        for trade_id, symbol, side, exit_time, pnl, fee in TRADES:
            _insert_trade(conn, trade_id, symbol, side, exit_time, pnl, fee)
        # Excluded: non-CLOSED row must never enter the curve.
        _insert_trade(
            conn, "open1", "BTCUSDT", "LONG",
            "2026-12-15T09:00:00+00:00", 999.0, 9.9, status="OPEN",
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_chronological_equity_curve_points(tmp_path):
    db_path = _create_populated_db(tmp_path / "curve.db")

    payload = build_equity_curve_from_db(db_path)

    curve = payload["curve"]
    assert [p["trade_id"] for p in curve] == [t[0] for t in TRADES]
    assert [p["symbol"] for p in curve] == [t[1] for t in TRADES]
    assert [p["side"] for p in curve] == [t[2] for t in TRADES]
    assert [p["exit_time"] for p in curve] == [t[3] for t in TRADES]
    assert [p["pnl"] for p in curve] == [t[4] for t in TRADES]
    assert [p["fee"] for p in curve] == [t[5] for t in TRADES]
    assert [p["cum_net_pnl"] for p in curve] == pytest.approx(
        [100.0, 50.0, 20.0, 100.0, -20.0, 20.0, 120.0, 110.0]
    )
    assert [p["cum_fees"] for p in curve] == pytest.approx(
        [1.0, 2.5, 4.0, 6.0, 7.0, 7.5, 8.5, 9.5]
    )
    assert [p["equity"] for p in curve] == pytest.approx(
        [10100.0, 10050.0, 10020.0, 10100.0, 9980.0, 10020.0, 10120.0, 10110.0]
    )
    assert [p["running_peak"] for p in curve] == pytest.approx(
        [10100.0, 10100.0, 10100.0, 10100.0, 10100.0, 10100.0, 10120.0, 10120.0]
    )
    assert [p["drawdown_abs"] for p in curve] == pytest.approx(
        [0.0, 50.0, 80.0, 0.0, 120.0, 80.0, 0.0, 10.0]
    )
    assert curve[1]["drawdown_pct"] == pytest.approx(50.0 / 10100.0 * 100.0)
    assert curve[4]["drawdown_pct"] == pytest.approx(120.0 / 10100.0 * 100.0)
    assert curve[7]["drawdown_pct"] == pytest.approx(10.0 / 10120.0 * 100.0)

    summary = payload["summary"]
    assert summary["trades"] == 8
    assert summary["wins"] == 4
    assert summary["losses"] == 4
    assert summary["net_pnl"] == pytest.approx(110.0)
    assert summary["total_fees"] == pytest.approx(9.5)
    assert summary["gross_pnl"] == pytest.approx(119.5)
    assert summary["final_equity"] == pytest.approx(10110.0)
    assert summary["peak_equity"] == pytest.approx(10120.0)
    assert summary["max_drawdown_abs"] == pytest.approx(120.0)
    assert summary["max_drawdown_pct"] == pytest.approx(120.0 / 10100.0 * 100.0)

    json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)


def test_recovered_and_unrecovered_drawdown_episodes(tmp_path):
    db_path = _create_populated_db(tmp_path / "episodes.db")

    payload = build_equity_curve_from_db(db_path)
    episodes = payload["drawdown_episodes"]

    assert len(episodes) == 3

    first = episodes[0]
    assert first["peak_equity"] == pytest.approx(10100.0)
    assert first["trough_equity"] == pytest.approx(10020.0)
    assert first["drawdown_abs"] == pytest.approx(80.0)
    assert first["drawdown_pct"] == pytest.approx(80.0 / 10100.0 * 100.0)
    assert first["start_time"] == "2026-12-15T02:00:00+00:00"  # t2
    assert first["trough_time"] == "2026-12-15T03:00:00+00:00"  # t3
    assert first["recovery_time"] == "2026-12-15T04:00:00+00:00"  # t4
    assert first["trades_in_episode"] == 3
    assert first["recovered"] is True

    second = episodes[1]
    assert second["peak_equity"] == pytest.approx(10100.0)
    assert second["trough_equity"] == pytest.approx(9980.0)
    assert second["drawdown_abs"] == pytest.approx(120.0)
    assert second["drawdown_pct"] == pytest.approx(120.0 / 10100.0 * 100.0)
    assert second["start_time"] == "2026-12-15T05:00:00+00:00"  # t5
    assert second["trough_time"] == "2026-12-15T05:00:00+00:00"  # t5
    assert second["recovery_time"] == "2026-12-15T07:00:00+00:00"  # t7
    assert second["trades_in_episode"] == 3
    assert second["recovered"] is True

    third = episodes[2]
    assert third["peak_equity"] == pytest.approx(10120.0)
    assert third["trough_equity"] == pytest.approx(10110.0)
    assert third["drawdown_abs"] == pytest.approx(10.0)
    assert third["drawdown_pct"] == pytest.approx(10.0 / 10120.0 * 100.0)
    assert third["start_time"] == "2026-12-15T08:00:00+00:00"  # t8
    assert third["trough_time"] == "2026-12-15T08:00:00+00:00"  # t8
    assert third["recovery_time"] is None
    assert third["trades_in_episode"] == 1
    assert third["recovered"] is False


def test_rolling_window_comparison(tmp_path):
    db_path = _create_populated_db(tmp_path / "rolling.db")

    payload = build_equity_curve_from_db(db_path, rolling_window=3)
    rolling = payload["rolling"]

    recent = rolling["recent_window"]  # t6,t7,t8
    assert recent["trades"] == 3
    assert recent["wins"] == 2
    assert recent["losses"] == 1
    assert recent["win_rate"] == pytest.approx(2 / 3)
    assert recent["net_pnl"] == pytest.approx(130.0)
    assert recent["total_fees"] == pytest.approx(2.5)
    assert recent["gross_pnl"] == pytest.approx(132.5)
    assert recent["avg_pnl"] == pytest.approx(130.0 / 3)
    assert recent["avg_fee"] == pytest.approx(2.5 / 3)

    prior = rolling["prior_trades"]  # t1..t5
    assert prior["trades"] == 5
    assert prior["wins"] == 2
    assert prior["losses"] == 3
    assert prior["win_rate"] == pytest.approx(0.4)
    assert prior["net_pnl"] == pytest.approx(-20.0)
    assert prior["total_fees"] == pytest.approx(7.0)
    assert prior["gross_pnl"] == pytest.approx(-13.0)
    assert prior["avg_pnl"] == pytest.approx(-4.0)
    assert prior["avg_fee"] == pytest.approx(1.4)


def test_since_exit_time_filtering(tmp_path):
    db_path = _create_populated_db(tmp_path / "since.db")

    payload = build_equity_curve_from_db(
        db_path, since_exit_time="2026-12-15T05:00:00+00:00"
    )

    # Curve rebuilds from initial_equity over filtered trades t5..t8.
    assert [p["trade_id"] for p in payload["curve"]] == ["t5", "t6", "t7", "t8"]
    assert [p["equity"] for p in payload["curve"]] == pytest.approx(
        [9880.0, 9920.0, 10020.0, 10010.0]
    )
    assert [p["cum_net_pnl"] for p in payload["curve"]] == pytest.approx(
        [-120.0, -80.0, 20.0, 10.0]
    )

    episodes = payload["drawdown_episodes"]
    assert len(episodes) == 2
    assert episodes[0]["peak_equity"] == pytest.approx(10000.0)
    assert episodes[0]["trough_equity"] == pytest.approx(9880.0)
    assert episodes[0]["recovered"] is True
    assert episodes[0]["trades_in_episode"] == 3
    assert episodes[1]["peak_equity"] == pytest.approx(10020.0)
    assert episodes[1]["trough_equity"] == pytest.approx(10010.0)
    assert episodes[1]["recovered"] is False
    assert episodes[1]["recovery_time"] is None

    # Default window (10) covers all filtered trades; prior is zeroed.
    assert payload["rolling"]["recent_window"]["trades"] == 4
    assert payload["rolling"]["prior_trades"] == _zero_bucket()


def test_empty_and_missing_tables(tmp_path):
    bare = tmp_path / "bare.db"
    sqlite3.connect(str(bare)).close()
    payload = build_equity_curve_from_db(bare)
    assert payload["curve"] == []
    assert payload["drawdown_episodes"] == []
    assert payload["rolling"] == {
        "recent_window": _zero_bucket(),
        "prior_trades": _zero_bucket(),
    }
    assert payload["summary"]["trades"] == 0
    assert payload["summary"]["final_equity"] == pytest.approx(10000.0)
    assert payload["summary"]["peak_equity"] == pytest.approx(10000.0)
    assert payload["summary"]["max_drawdown_abs"] == 0.0
    assert payload["summary"]["max_drawdown_pct"] == 0.0

    empty = tmp_path / "empty.db"
    conn = sqlite3.connect(str(empty))
    try:
        _create_schema(conn)
        conn.commit()
    finally:
        conn.close()
    payload = build_equity_curve_from_db(empty, initial_equity=5000.0)
    assert payload["curve"] == []
    assert payload["drawdown_episodes"] == []
    assert payload["rolling"]["recent_window"] == _zero_bucket()
    assert payload["rolling"]["prior_trades"] == _zero_bucket()
    assert payload["summary"]["final_equity"] == pytest.approx(5000.0)


def test_missing_db_and_invalid_inputs_rejected(tmp_path):
    with pytest.raises(FileNotFoundError):
        build_equity_curve_from_db(tmp_path / "missing.db")

    db_path = _create_populated_db(tmp_path / "invalid.db")
    with pytest.raises(ValueError):
        build_equity_curve_from_db(db_path, since_exit_time="not-a-timestamp")
    with pytest.raises(ValueError):
        build_equity_curve_from_db(db_path, since_exit_time="")
    for bad_equity in (0.0, -5.0, float("nan"), float("inf"), True, "abc"):
        with pytest.raises(ValueError):
            build_equity_curve_from_db(db_path, initial_equity=bad_equity)
    for bad_window in (0, -1, 2.5, True, "3"):
        with pytest.raises(ValueError):
            build_equity_curve_from_db(db_path, rolling_window=bad_window)


def test_strict_read_only_guarantee(tmp_path):
    db_path = _create_populated_db(tmp_path / "readonly.db")
    before_hash = _file_sha256(db_path)
    before_mtime_ns = db_path.stat().st_mtime_ns

    payload = build_equity_curve_from_db(db_path)
    assert len(payload["curve"]) == 8

    assert _file_sha256(db_path) == before_hash
    assert db_path.stat().st_mtime_ns == before_mtime_ns
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db_path) + suffix).exists()


def test_cli_main_markdown_and_json(tmp_path, capsys):
    db_path = _create_populated_db(tmp_path / "cli.db")

    assert main(["--db", str(db_path)]) == 0
    markdown = capsys.readouterr().out
    assert "Equity Curve" in markdown
    assert "Drawdown Episodes" in markdown
    assert "Rolling Comparison" in markdown
    assert "t1" in markdown
    assert "t8" in markdown

    assert (
        main(
            [
                "--db",
                str(db_path),
                "--initial-equity",
                "10000",
                "--window",
                "3",
                "--since",
                "2026-12-15T05:00:00+00:00",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert [p["trade_id"] for p in payload["curve"]] == ["t5", "t6", "t7", "t8"]
    assert payload["rolling_window"] == 3
    assert payload["rolling"]["recent_window"]["trades"] == 3
    assert payload["rolling"]["prior_trades"]["trades"] == 1


def test_cli_subprocess_module_entrypoint(tmp_path):
    db_path = _create_populated_db(tmp_path / "subprocess.db")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.analysis.equity_curve",
            "--db",
            str(db_path),
            "--window",
            "3",
            "--json",
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert len(payload["curve"]) == 8
    assert payload["summary"]["final_equity"] == pytest.approx(10110.0)
    assert payload["rolling"]["recent_window"]["net_pnl"] == pytest.approx(130.0)
    assert payload["drawdown_episodes"][2]["recovered"] is False
