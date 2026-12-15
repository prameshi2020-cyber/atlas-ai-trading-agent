import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from app.analysis.symbol_breakdown import build_trade_breakdown_from_db, main

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _create_db(path: Path) -> Path:
    conn = sqlite3.connect(str(path))
    try:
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
        conn.commit()
    finally:
        conn.close()
    return path


def _insert_trade(conn: sqlite3.Connection, **values) -> None:
    conn.execute(
        """
        INSERT INTO trade_journal (
            trade_id, symbol, side, quantity, entry_price, exit_price,
            entry_time, exit_time, pnl, fee, status, exit_reason
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            values.get("trade_id"),
            values["symbol"],
            values["side"],
            values.get("quantity", 1.0),
            values.get("entry_price", 100.0),
            values.get("exit_price", 100.0),
            values["entry_time"],
            values["exit_time"],
            values["pnl"],
            values["fee"],
            values.get("status", "CLOSED"),
            values.get("exit_reason"),
        ],
    )


def _create_populated_db(path: Path) -> Path:
    _create_db(path)
    conn = sqlite3.connect(str(path))
    try:
        # 1: BTC LONG win, 1h hold, strategy reversal.
        _insert_trade(
            conn, trade_id="t1", symbol="BTCUSDT", side="LONG",
            entry_time="2026-12-15T10:00:00+00:00",
            exit_time="2026-12-15T11:00:00+00:00",
            pnl=49.5, fee=0.5, exit_reason="strategy reversal",
        )
        # 2: BTC LONG loss, 30min hold, stop loss.
        _insert_trade(
            conn, trade_id="t2", symbol="BTCUSDT", side="LONG",
            entry_time="2026-12-15T12:00:00+00:00",
            exit_time="2026-12-15T12:30:00+00:00",
            pnl=-22.0, fee=2.0, exit_reason="stop loss",
        )
        # 3: BTC SHORT win, 10min hold, take profit.
        _insert_trade(
            conn, trade_id="t3", symbol="BTCUSDT", side="SHORT",
            entry_time="2026-12-15T09:00:00+00:00",
            exit_time="2026-12-15T09:10:00+00:00",
            pnl=38.0, fee=2.0, exit_reason="take profit",
        )
        # 4: ETH SHORT loss, invalid timestamps, null exit reason.
        _insert_trade(
            conn, trade_id="t4", symbol="ETHUSDT", side="SHORT",
            entry_time="not-a-time", exit_time="also-not-a-time",
            pnl=-10.0, fee=1.0, exit_reason=None,
        )
        # 5: ETH LONG breakeven (counts as loss: pnl <= 0), blank reason.
        _insert_trade(
            conn, trade_id="t5", symbol="ETHUSDT", side="LONG",
            entry_time="2026-12-15T08:00:00+00:00",
            exit_time="2026-12-15T08:05:00+00:00",
            pnl=0.0, fee=0.3, exit_reason="",
        )
        # 6: OPEN row — must be excluded from every breakdown.
        _insert_trade(
            conn, trade_id="t6", symbol="BTCUSDT", side="LONG",
            entry_time="2026-12-15T22:00:00+00:00",
            exit_time="2026-12-15T23:00:00+00:00",
            pnl=999.0, fee=999.0, status="OPEN", exit_reason="stop loss",
        )
        # 7: SOL LONG win on 2026-12-14 (excluded by the since filter).
        _insert_trade(
            conn, trade_id="t7", symbol="SOLUSDT", side="LONG",
            entry_time="2026-12-14T00:00:00+00:00",
            exit_time="2026-12-14T00:01:00+00:00",
            pnl=5.0, fee=0.1, exit_reason="stop loss",
        )
        # 8: DOGE SHORT loss, invalid timestamps (avg_hold None alone).
        _insert_trade(
            conn, trade_id="t8", symbol="DOGEUSDT", side="SHORT",
            entry_time="bad", exit_time="bad",
            pnl=-3.0, fee=0.2, exit_reason="stop loss",
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_empty_trade_journal_returns_empty_breakdowns(tmp_path):
    db_path = _create_db(tmp_path / "empty.db")

    breakdown = build_trade_breakdown_from_db(db_path)

    assert breakdown == {"by_symbol": {}, "by_side": {}, "by_exit_reason": {}}


def test_grouping_math_by_symbol_side_exit_reason(tmp_path):
    db_path = _create_populated_db(tmp_path / "populated.db")

    breakdown = build_trade_breakdown_from_db(db_path)

    # --- by_symbol ---
    btc = breakdown["by_symbol"]["BTCUSDT"]
    assert isinstance(btc["trades"], int) and btc["trades"] == 3
    assert btc["wins"] == 2
    assert btc["losses"] == 1
    assert btc["win_rate"] == pytest.approx(2 / 3)
    assert breakdown["by_symbol"]["BTCUSDT"]["win_rate"] == pytest.approx(0.6667, abs=1e-3)
    assert btc["net_pnl"] == pytest.approx(65.5)
    assert btc["total_fees"] == pytest.approx(4.5)
    assert btc["gross_pnl"] == pytest.approx(70.0)
    assert btc["gross_pnl"] == pytest.approx(btc["net_pnl"] + btc["total_fees"])
    assert btc["avg_pnl"] == pytest.approx(65.5 / 3)
    assert btc["avg_fee"] == pytest.approx(1.5)
    assert btc["avg_hold_seconds"] == pytest.approx((3600 + 1800 + 600) / 3)

    eth = breakdown["by_symbol"]["ETHUSDT"]
    assert eth["trades"] == 2
    assert eth["wins"] == 0
    assert eth["losses"] == 2  # pnl <= 0 counts the breakeven trade as a loss
    assert eth["win_rate"] == pytest.approx(0.0)
    assert eth["net_pnl"] == pytest.approx(-10.0)
    assert eth["total_fees"] == pytest.approx(1.3)
    assert eth["gross_pnl"] == pytest.approx(-8.7)
    assert eth["avg_hold_seconds"] == pytest.approx(300.0)  # invalid row excluded

    sol = breakdown["by_symbol"]["SOLUSDT"]
    assert sol["trades"] == 1
    assert sol["win_rate"] == pytest.approx(1.0)
    assert sol["net_pnl"] == pytest.approx(5.0)
    assert sol["avg_hold_seconds"] == pytest.approx(60.0)

    doge = breakdown["by_symbol"]["DOGEUSDT"]
    assert doge["trades"] == 1
    assert doge["avg_hold_seconds"] is None

    # --- by_side ---
    long_group = breakdown["by_side"]["LONG"]
    assert long_group["trades"] == 4
    assert long_group["wins"] == 2
    assert long_group["losses"] == 2
    assert long_group["win_rate"] == pytest.approx(0.5)
    assert long_group["net_pnl"] == pytest.approx(32.5)
    assert long_group["total_fees"] == pytest.approx(2.9)
    assert long_group["gross_pnl"] == pytest.approx(35.4)
    assert long_group["avg_hold_seconds"] == pytest.approx(
        (3600 + 1800 + 300 + 60) / 4
    )

    short_group = breakdown["by_side"]["SHORT"]
    assert short_group["trades"] == 3
    assert short_group["wins"] == 1
    assert short_group["losses"] == 2
    assert short_group["win_rate"] == pytest.approx(1 / 3)
    assert short_group["net_pnl"] == pytest.approx(25.0)
    assert short_group["total_fees"] == pytest.approx(3.2)
    assert short_group["gross_pnl"] == pytest.approx(28.2)
    assert short_group["avg_hold_seconds"] == pytest.approx(600.0)

    # --- by_exit_reason (null/blank normalized to "unknown") ---
    by_reason = breakdown["by_exit_reason"]
    assert by_reason["strategy reversal"]["trades"] == 1
    assert by_reason["strategy reversal"]["net_pnl"] == pytest.approx(49.5)
    assert by_reason["strategy reversal"]["gross_pnl"] == pytest.approx(50.0)
    assert by_reason["strategy reversal"]["avg_hold_seconds"] == pytest.approx(3600.0)
    assert by_reason["take profit"]["net_pnl"] == pytest.approx(38.0)

    stop_loss = by_reason["stop loss"]  # OPEN row t6 excluded
    assert stop_loss["trades"] == 3
    assert stop_loss["wins"] == 1
    assert stop_loss["losses"] == 2
    assert stop_loss["net_pnl"] == pytest.approx(-20.0)
    assert stop_loss["total_fees"] == pytest.approx(2.3)
    assert stop_loss["gross_pnl"] == pytest.approx(-17.7)
    assert stop_loss["avg_hold_seconds"] == pytest.approx((1800 + 60) / 2)

    unknown = by_reason["unknown"]
    assert unknown["trades"] == 2
    assert unknown["wins"] == 0
    assert unknown["losses"] == 2
    assert unknown["net_pnl"] == pytest.approx(-10.0)
    assert unknown["total_fees"] == pytest.approx(1.3)
    assert unknown["gross_pnl"] == pytest.approx(-8.7)
    assert unknown["avg_hold_seconds"] == pytest.approx(300.0)


def test_since_exit_time_filtering(tmp_path):
    db_path = _create_populated_db(tmp_path / "since.db")

    breakdown = build_trade_breakdown_from_db(
        db_path, since_exit_time="2026-12-15T00:00:00+00:00"
    )

    # SOL (2026-12-14) and invalid-timestamp rows (ETH t4, DOGE t8) drop out.
    assert set(breakdown["by_symbol"]) == {"BTCUSDT", "ETHUSDT"}

    eth = breakdown["by_symbol"]["ETHUSDT"]
    assert eth["trades"] == 1
    assert eth["net_pnl"] == pytest.approx(0.0)
    assert eth["total_fees"] == pytest.approx(0.3)
    assert eth["avg_hold_seconds"] == pytest.approx(300.0)

    long_group = breakdown["by_side"]["LONG"]
    assert long_group["trades"] == 3
    assert long_group["wins"] == 1
    assert long_group["losses"] == 2
    assert long_group["win_rate"] == pytest.approx(1 / 3)
    assert long_group["net_pnl"] == pytest.approx(27.5)
    assert long_group["total_fees"] == pytest.approx(2.8)
    assert long_group["gross_pnl"] == pytest.approx(30.3)
    assert long_group["avg_hold_seconds"] == pytest.approx(
        (3600 + 1800 + 300) / 3
    )

    short_group = breakdown["by_side"]["SHORT"]
    assert short_group["trades"] == 1
    assert short_group["net_pnl"] == pytest.approx(38.0)

    stop_loss = breakdown["by_exit_reason"]["stop loss"]
    assert stop_loss["trades"] == 1
    assert stop_loss["net_pnl"] == pytest.approx(-22.0)
    assert stop_loss["avg_hold_seconds"] == pytest.approx(1800.0)

    unknown = breakdown["by_exit_reason"]["unknown"]
    assert unknown["trades"] == 1
    assert unknown["net_pnl"] == pytest.approx(0.0)


def test_strict_read_only_no_sidecars(tmp_path):
    db_path = _create_populated_db(tmp_path / "readonly.db")
    before_hash = _file_sha256(db_path)
    before_mtime_ns = db_path.stat().st_mtime_ns

    breakdown = build_trade_breakdown_from_db(db_path)
    assert breakdown["by_symbol"]["BTCUSDT"]["trades"] == 3

    assert _file_sha256(db_path) == before_hash
    assert db_path.stat().st_mtime_ns == before_mtime_ns
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db_path) + suffix).exists()


def test_cli_main_markdown_and_json(tmp_path, capsys):
    db_path = _create_populated_db(tmp_path / "cli.db")

    assert main(["--db", str(db_path)]) == 0
    markdown = capsys.readouterr().out
    assert "By Symbol" in markdown
    assert "By Side" in markdown
    assert "By Exit Reason" in markdown
    assert "BTCUSDT" in markdown
    assert "65.50" in markdown
    assert "unknown" in markdown

    assert (
        main(
            [
                "--db",
                str(db_path),
                "--since",
                "2026-12-15T00:00:00+00:00",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["by_symbol"]["BTCUSDT"]["net_pnl"] == pytest.approx(65.5)
    assert "SOLUSDT" not in payload["by_symbol"]


def test_cli_subprocess_module_entrypoint(tmp_path):
    db_path = _create_populated_db(tmp_path / "subprocess.db")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.analysis.symbol_breakdown",
            "--db",
            str(db_path),
            "--json",
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["by_side"]["LONG"]["trades"] == 4
    assert payload["by_side"]["LONG"]["net_pnl"] == pytest.approx(32.5)
    assert payload["by_exit_reason"]["unknown"]["trades"] == 2
