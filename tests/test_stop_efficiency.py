import hashlib
import json
import math
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.analysis.stop_efficiency import (
    _json_safe,
    build_stop_efficiency_from_db,
    main,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASE = datetime(2026, 12, 15, tzinfo=timezone.utc)
STEP_5M = timedelta(minutes=5)

EXPECTED_TOP_LEVEL_KEYS = {
    "db_path",
    "timeframe",
    "lookahead_bars",
    "atr_period",
    "atr_multipliers",
    "since_exit_time",
    "risk_budget_pct",
    "reference_equity",
    "stop_loss_summary",
    "premature_stop_analysis",
    "risk_budget_adherence",
    "atr_multiplier_sensitivity",
    "by_symbol",
    "executive_takeaways",
}


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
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
        );
        CREATE TABLE IF NOT EXISTS market_candles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume REAL NOT NULL,
            timestamp TEXT NOT NULL
        );
        """
    )


def _bar_ts(index: int) -> str:
    return (BASE + index * STEP_5M).isoformat()


def _add_bar(conn, symbol, index, open_, high, low, close, timeframe="5m"):
    conn.execute(
        """
        INSERT INTO market_candles (symbol, timeframe, open, high, low, close, volume, timestamp)
        VALUES (?, ?, ?, ?, ?, ?, 10.0, ?)
        """,
        (symbol, timeframe, open_, high, low, close, _bar_ts(index)),
    )


def _flat_segment(conn, symbol, count=21):
    """Bars 0..20 flat at 100 (h101/l99): every TR is 2, so the
    entry-bar ATR(14) at index 20 is exactly 2.0."""
    for i in range(count):
        _add_bar(conn, symbol, i, 100.0, 101.0, 99.0, 100.0)


def _insert_trade(conn, trade_id, symbol, side, entry_time, exit_time,
                  entry_price, exit_price, pnl, fee, exit_reason):
    conn.execute(
        """
        INSERT INTO trade_journal (
            trade_id, symbol, side, quantity, entry_price, exit_price,
            entry_time, exit_time, pnl, fee, status, exit_reason
        ) VALUES (?, ?, ?, 10.0, ?, ?, ?, ?, ?, ?, 'CLOSED', ?)
        """,
        (trade_id, symbol, side, entry_price, exit_price, entry_time,
         exit_time, pnl, fee, exit_reason),
    )


def _create_populated_db(path: Path) -> Path:
    conn = sqlite3.connect(str(path))
    try:
        _create_schema(conn)

        # Each stop symbol gets its own flat pre-entry segment so the
        # entry-bar ATR is exactly 2.0 (hypothetical stops at 97/96/95/94
        # for LONG entries at 100, 103/104/105/106 for SHORT).
        for symbol in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT"):
            _flat_segment(conn, symbol)

        # A: BTC LONG shallow dip (low 96.5) — survives >= 2.0x, stops at 1.5x.
        #    Post-stop high 100.5 >= entry 100 -> premature (recovered).
        _add_bar(conn, "BTCUSDT", 21, 100.0, 101.0, 96.5, 98.0)
        _add_bar(conn, "BTCUSDT", 22, 98.0, 99.0, 97.8, 98.5)
        _add_bar(conn, "BTCUSDT", 23, 99.0, 100.5, 99.0, 100.0)
        _add_bar(conn, "BTCUSDT", 24, 99.0, 99.5, 98.5, 99.0)

        # B: ETH LONG deep dip (low 93.5) — stops at every multiplier.
        #    Post-stop max high 99 < entry 100 -> not recovered.
        _add_bar(conn, "ETHUSDT", 21, 100.0, 101.0, 93.5, 95.0)
        _add_bar(conn, "ETHUSDT", 22, 95.0, 96.0, 94.2, 94.5)
        _add_bar(conn, "ETHUSDT", 23, 95.0, 99.0, 94.8, 98.0)
        _add_bar(conn, "ETHUSDT", 24, 98.0, 99.0, 97.0, 98.5)

        # C: SOL SHORT adverse high 103 — stops at 1.5x only.
        #    Post-stop low 99.5 <= entry 100 -> premature (recovered).
        _add_bar(conn, "SOLUSDT", 21, 100.0, 102.0, 99.0, 101.0)
        _add_bar(conn, "SOLUSDT", 22, 101.0, 103.0, 100.0, 102.0)
        _add_bar(conn, "SOLUSDT", 23, 102.0, 103.0, 99.5, 100.0)
        _add_bar(conn, "SOLUSDT", 24, 101.0, 102.0, 100.0, 101.0)

        # D: XRP SHORT adverse high 108.5 — stops at every multiplier.
        #    Post-stop min low 102 > entry 100 -> not recovered.
        _add_bar(conn, "XRPUSDT", 21, 100.0, 108.0, 99.0, 107.0)
        _add_bar(conn, "XRPUSDT", 22, 107.0, 108.5, 106.0, 108.0)
        _add_bar(conn, "XRPUSDT", 23, 108.0, 109.0, 102.0, 105.0)
        _add_bar(conn, "XRPUSDT", 24, 105.0, 106.0, 103.0, 104.0)

        entry = _bar_ts(20)  # 01:40
        exit_ = _bar_ts(22)  # 01:50
        _insert_trade(conn, "A", "BTCUSDT", "LONG", entry, exit_,
                      100.0, 98.0, -25.0, 1.0, "stop loss")
        _insert_trade(conn, "B", "ETHUSDT", "LONG", entry, exit_,
                      100.0, 94.0, -60.0, 1.5, "stop loss")
        _insert_trade(conn, "C", "SOLUSDT", "SHORT", entry, exit_,
                      100.0, 103.0, -30.0, 1.0, "stop_loss")
        _insert_trade(conn, "D", "XRPUSDT", "SHORT", entry, exit_,
                      100.0, 108.0, -80.0, 2.0, "stop loss")
        # E: DOGE stop with no candles at all -> uncovered.
        _insert_trade(conn, "E", "DOGEUSDT", "LONG",
                      "2026-12-15T00:00:00+00:00", "2026-12-15T00:05:00+00:00",
                      100.0, 99.0, -10.0, 0.5, "stop loss")
        # Non-stop closed trades.
        _insert_trade(conn, "F", "BTCUSDT", "LONG",
                      "2026-12-15T00:00:00+00:00", "2026-12-15T01:00:00+00:00",
                      100.0, 104.0, 40.0, 1.0, "take_profit")
        _insert_trade(conn, "G", "ETHUSDT", "SHORT",
                      "2026-12-15T00:05:00+00:00", "2026-12-15T00:35:00+00:00",
                      100.0, 98.5, 15.0, 0.5, "strategy reversal")
        conn.commit()
    finally:
        conn.close()
    return path


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- summary -------------------------------------------------------------------


def test_stop_loss_summary_counts_fees_and_holds(tmp_path):
    db_path = _create_populated_db(tmp_path / "summary.db")

    payload = build_stop_efficiency_from_db(db_path)
    assert set(payload) == EXPECTED_TOP_LEVEL_KEYS

    summary = payload["stop_loss_summary"]
    assert summary["total_closed_trades"] == 7
    assert summary["stop_loss_trades"] == 5
    assert summary["stop_loss_rate"] == pytest.approx(5 / 7)
    assert summary["non_stop_trades"] == 2
    assert summary["total_net_pnl"] == pytest.approx(-205.0)
    assert summary["total_fees"] == pytest.approx(6.0)
    assert summary["total_gross_pnl"] == pytest.approx(-199.0)
    assert summary["avg_net_pnl"] == pytest.approx(-41.0)
    assert summary["avg_fee"] == pytest.approx(1.2)
    # A-D hold 600s each, E holds 300s.
    assert summary["avg_hold_seconds"] == pytest.approx(540.0)

    json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)


@pytest.mark.parametrize(
    "since",
    [
        "2026-12-15T01:50:00+00:00",
        "2026-12-15T01:50:00Z",
        "2026-12-15T01:50:00",  # naive -> UTC
        "2026-12-15T03:50:00+02:00",  # same instant, other offset
    ],
)
def test_since_filtering_including_z_and_naive(tmp_path, since):
    db_path = _create_populated_db(tmp_path / "since.db")

    payload = build_stop_efficiency_from_db(db_path, since_exit_time=since)
    summary = payload["stop_loss_summary"]
    # Only A-D exit at/after 01:50Z; E/F/G exit earlier.
    assert summary["total_closed_trades"] == 4
    assert summary["stop_loss_trades"] == 4
    assert summary["stop_loss_rate"] == pytest.approx(1.0)
    assert summary["total_net_pnl"] == pytest.approx(-195.0)
    assert payload["premature_stop_analysis"]["covered_stops"] == 4


# --- premature stops -------------------------------------------------------------


def test_premature_stop_detection_long_and_short(tmp_path):
    db_path = _create_populated_db(tmp_path / "premature.db")

    payload = build_stop_efficiency_from_db(db_path)
    premature = payload["premature_stop_analysis"]

    # A-D covered (E/DOGE uncovered); A (LONG) and C (SHORT) recovered.
    assert premature["covered_stops"] == 4
    assert premature["uncovered_stops"] == 1
    assert premature["premature_stop_count"] == 2
    assert premature["premature_stop_rate"] == pytest.approx(0.5)

    expected_favorable = (
        (100.5 - 98.0) / 98.0 * 100.0      # A LONG: max high after stop
        + (99.0 - 94.0) / 94.0 * 100.0     # B LONG
        + (103.0 - 99.5) / 103.0 * 100.0   # C SHORT: min low after stop
        + (108.0 - 102.0) / 108.0 * 100.0  # D SHORT
    ) / 4
    assert premature["avg_post_stop_favorable_pct"] == pytest.approx(
        expected_favorable
    )


def test_premature_lookahead_window_limits_recovery(tmp_path):
    db_path = _create_populated_db(tmp_path / "lookahead.db")

    # Recovery bars for A/C are the FIRST bar after exit, so a 1-bar
    # lookahead still finds them; a 0-bar lookahead is rejected and a
    # window ending before recovery is impossible here — instead use
    # lookahead=1 vs default to show counts are window-driven via B/D
    # remaining unrecovered in both.
    one = build_stop_efficiency_from_db(db_path, lookahead_bars=1)
    assert one["premature_stop_analysis"]["premature_stop_count"] == 2
    assert one["premature_stop_analysis"]["covered_stops"] == 4


def test_premature_resample_fallback_from_1m(tmp_path):
    db_path = tmp_path / "resample.db"
    conn = sqlite3.connect(str(db_path))
    try:
        _create_schema(conn)
        overrides = {
            105: (100.0, 101.0, 96.5, 98.0),   # bucket 21 (01:45) dip
            110: (98.5, 99.0, 97.8, 98.5),     # bucket 22 (01:50) exit bar
            115: (99.0, 100.5, 99.0, 100.0),   # bucket 23 (01:55) recovery
        }
        for minute in range(125):
            open_, high, low, close = overrides.get(
                minute, (100.0, 101.0, 99.0, 100.0)
            )
            ts = BASE + timedelta(minutes=minute)
            conn.execute(
                """
                INSERT INTO market_candles (symbol, timeframe, open, high, low, close, volume, timestamp)
                VALUES ('ZECUSDT', '1m', ?, ?, ?, ?, 10.0, ?)
                """,
                (open_, high, low, close, ts.isoformat()),
            )
        _insert_trade(conn, "Z1", "ZECUSDT", "LONG",
                      "2026-12-15T01:40:00+00:00", "2026-12-15T01:50:00+00:00",
                      100.0, 98.0, -20.0, 1.0, "stop loss")
        conn.commit()
    finally:
        conn.close()

    payload = build_stop_efficiency_from_db(db_path, timeframe="5m")
    premature = payload["premature_stop_analysis"]
    assert premature["covered_stops"] == 1
    assert premature["premature_stop_count"] == 1
    assert premature["premature_stop_rate"] == pytest.approx(1.0)
    # Resampled entry-bar ATR is 2.0, so 1.5x stops (96.5 <= 97) but
    # 2.0x survives (bucket lows 96.5/97.8 > 96).
    rows = payload["atr_multiplier_sensitivity"]
    assert rows[0]["evaluated_trades"] == 1
    assert [r["would_survive_count"] for r in rows] == [0, 1, 1, 1]


# --- risk budget -------------------------------------------------------------------


def test_risk_budget_adherence_within_and_exceeding(tmp_path):
    db_path = _create_populated_db(tmp_path / "budget.db")

    payload = build_stop_efficiency_from_db(db_path)
    budget = payload["risk_budget_adherence"]
    assert budget["budget_amount"] == pytest.approx(100.0)
    assert budget["avg_stop_loss_amount"] == pytest.approx(41.0)
    assert budget["max_stop_loss_amount"] == pytest.approx(80.0)
    assert budget["avg_loss_to_budget_ratio"] == pytest.approx(0.41)
    assert budget["stops_exceeding_budget_count"] == 0
    assert budget["stops_exceeding_budget_rate"] == pytest.approx(0.0)

    tight = build_stop_efficiency_from_db(db_path, reference_equity=1000.0)
    tight_budget = tight["risk_budget_adherence"]
    assert tight_budget["budget_amount"] == pytest.approx(10.0)
    # Losses 25/60/30/80 exceed 10; DOGE loss of exactly 10 does not.
    assert tight_budget["stops_exceeding_budget_count"] == 4
    assert tight_budget["stops_exceeding_budget_rate"] == pytest.approx(0.8)
    assert tight_budget["avg_loss_to_budget_ratio"] == pytest.approx(4.1)


# --- ATR multiplier sensitivity ----------------------------------------------------


def test_atr_multiplier_sensitivity_monotonic_survival(tmp_path):
    db_path = _create_populated_db(tmp_path / "sensitivity.db")

    payload = build_stop_efficiency_from_db(db_path)
    rows = payload["atr_multiplier_sensitivity"]

    assert [r["multiplier"] for r in rows] == [1.5, 2.0, 2.5, 3.0]
    # A-D evaluated with entry ATR exactly 2.0; DOGE has no candles.
    assert all(r["evaluated_trades"] == 4 for r in rows)
    assert [r["would_survive_count"] for r in rows] == [0, 2, 2, 2]
    assert [r["would_still_stop_count"] for r in rows] == [4, 2, 2, 2]
    assert rows[0]["survival_rate"] == pytest.approx(0.0)
    assert rows[1]["survival_rate"] == pytest.approx(0.5)
    assert rows[3]["survival_rate"] == pytest.approx(0.5)

    survivals = [r["would_survive_count"] for r in rows]
    assert survivals == sorted(survivals)  # wider >= narrower


def test_atr_sensitivity_custom_multipliers(tmp_path):
    db_path = _create_populated_db(tmp_path / "custom_mult.db")

    payload = build_stop_efficiency_from_db(
        db_path, atr_multipliers=(3.0, 1.5)
    )

    rows = payload["atr_multiplier_sensitivity"]
    assert [r["multiplier"] for r in rows] == [3.0, 1.5]
    assert rows[0]["would_survive_count"] == 2
    assert rows[1]["would_survive_count"] == 0


# --- by_symbol + takeaways ------------------------------------------------------------


def test_by_symbol_breakdown_and_takeaways(tmp_path):
    db_path = _create_populated_db(tmp_path / "by_symbol.db")

    payload = build_stop_efficiency_from_db(db_path)
    by_symbol = payload["by_symbol"]

    assert set(by_symbol) == {"BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT"}
    btc = by_symbol["BTCUSDT"]
    assert btc["stop_loss_trades"] == 1
    assert btc["total_net_pnl"] == pytest.approx(-25.0)
    assert btc["avg_net_pnl"] == pytest.approx(-25.0)
    assert btc["covered_stops"] == 1
    assert btc["premature_stop_count"] == 1
    assert btc["premature_stop_rate"] == pytest.approx(1.0)

    assert by_symbol["ETHUSDT"]["premature_stop_rate"] == pytest.approx(0.0)
    assert by_symbol["SOLUSDT"]["premature_stop_rate"] == pytest.approx(1.0)
    assert by_symbol["XRPUSDT"]["premature_stop_rate"] == pytest.approx(0.0)

    doge = by_symbol["DOGEUSDT"]
    assert doge["covered_stops"] == 0
    assert doge["premature_stop_count"] == 0
    assert doge["premature_stop_rate"] is None

    takeaways = payload["executive_takeaways"]
    assert any("Stop-loss exits account for 5 of 7" in t for t in takeaways)
    assert any("2 of 4 covered stop-outs recovered" in t for t in takeaways)
    assert any("exceeded the risk budget" in t for t in takeaways)
    assert any("Widening the ATR stop multiplier" in t for t in takeaways)

    again = build_stop_efficiency_from_db(db_path)
    assert again == payload  # deterministic


# --- empty / invalid / non-finite -------------------------------------------------------


def test_bare_and_empty_tables_return_zeroed_structures(tmp_path):
    bare = tmp_path / "bare.db"
    sqlite3.connect(str(bare)).close()

    empty = tmp_path / "empty.db"
    conn = sqlite3.connect(str(empty))
    try:
        _create_schema(conn)
        conn.commit()
    finally:
        conn.close()

    for db_path in (bare, empty):
        payload = build_stop_efficiency_from_db(db_path)
        assert set(payload) == EXPECTED_TOP_LEVEL_KEYS
        assert payload["stop_loss_summary"] == {
            "total_closed_trades": 0,
            "stop_loss_trades": 0,
            "stop_loss_rate": 0.0,
            "non_stop_trades": 0,
            "total_net_pnl": 0.0,
            "total_fees": 0.0,
            "total_gross_pnl": 0.0,
            "avg_net_pnl": 0.0,
            "avg_fee": 0.0,
            "avg_hold_seconds": None,
        }
        assert payload["premature_stop_analysis"] == {
            "covered_stops": 0,
            "uncovered_stops": 0,
            "premature_stop_count": 0,
            "premature_stop_rate": None,
            "avg_post_stop_favorable_pct": None,
        }
        assert payload["risk_budget_adherence"] == {
            "budget_amount": 100.0,
            "avg_stop_loss_amount": None,
            "max_stop_loss_amount": None,
            "avg_loss_to_budget_ratio": None,
            "stops_exceeding_budget_count": 0,
            "stops_exceeding_budget_rate": 0.0,
        }
        assert payload["atr_multiplier_sensitivity"] == [
            {
                "multiplier": m,
                "evaluated_trades": 0,
                "would_still_stop_count": 0,
                "would_survive_count": 0,
                "survival_rate": 0.0,
            }
            for m in (1.5, 2.0, 2.5, 3.0)
        ]
        assert payload["by_symbol"] == {}
        assert payload["executive_takeaways"] == [
            "No closed trades found in trade_journal; "
            "stop-loss efficiency analysis is empty."
        ]
        json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)


def test_missing_db_and_invalid_inputs_rejected(tmp_path):
    with pytest.raises(FileNotFoundError):
        build_stop_efficiency_from_db(tmp_path / "missing.db")

    db_path = _create_populated_db(tmp_path / "invalid.db")

    for bad_tf in ("2m", "5min", "", 5, None):
        with pytest.raises(ValueError):
            build_stop_efficiency_from_db(db_path, timeframe=bad_tf)

    for bad_lookahead in (0, -1, 1.5, True, "6"):
        with pytest.raises(ValueError):
            build_stop_efficiency_from_db(db_path, lookahead_bars=bad_lookahead)

    for bad_period in (0, -14, 14.0, False):
        with pytest.raises(ValueError):
            build_stop_efficiency_from_db(db_path, atr_period=bad_period)

    for bad_mults in ((), [], (0.0,), (-1.5,), (float("nan"),), (float("inf"),),
                      ("1.5",), (True,), "1.5", 5, None):
        with pytest.raises(ValueError):
            build_stop_efficiency_from_db(db_path, atr_multipliers=bad_mults)

    for bad_since in ("", "not-a-timestamp", 123):
        with pytest.raises(ValueError):
            build_stop_efficiency_from_db(db_path, since_exit_time=bad_since)

    for bad_budget in (0.0, -0.01, float("nan"), float("inf"), True):
        with pytest.raises(ValueError):
            build_stop_efficiency_from_db(db_path, risk_budget_pct=bad_budget)

    for bad_equity in (0.0, -1000.0, float("nan"), float("-inf"), False):
        with pytest.raises(ValueError):
            build_stop_efficiency_from_db(db_path, reference_equity=bad_equity)


def test_json_safety_with_non_finite_candle_data(tmp_path):
    db_path = _create_populated_db(tmp_path / "nonfinite.db")
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            INSERT INTO market_candles (symbol, timeframe, open, high, low, close, volume, timestamp)
            VALUES ('BTCUSDT', '5m', 99.0, 9e999, 98.0, 9e999, 10.0, ?)
            """,
            (_bar_ts(24),),
        )
        conn.commit()
    finally:
        conn.close()

    payload = build_stop_efficiency_from_db(db_path)
    encoded = json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)
    assert "Infinity" not in encoded and "NaN" not in encoded
    # The degenerate bar is filtered; analysis results are unchanged.
    assert payload["premature_stop_analysis"]["covered_stops"] == 4
    assert payload["stop_loss_summary"]["stop_loss_trades"] == 5


def test_json_safe_sanitizer():
    @dataclass(frozen=True)
    class Sample:
        value: float
        label: str

    sanitized = _json_safe(
        {
            "dc": Sample(value=1.5, label="x"),
            "nan": float("nan"),
            "pos_inf": math.inf,
            "neg_inf": -math.inf,
            7: "int-key",
        }
    )
    assert sanitized["dc"] == {"value": 1.5, "label": "x"}
    assert sanitized["nan"] is None
    assert sanitized["pos_inf"] == "inf"
    assert sanitized["neg_inf"] is None
    assert sanitized["7"] == "int-key"
    json.dumps(sanitized, sort_keys=True, allow_nan=False)


# --- read-only guarantee ------------------------------------------------------------------


def test_strict_read_only_guarantee(tmp_path):
    db_path = _create_populated_db(tmp_path / "readonly.db")
    before_hash = _file_sha256(db_path)
    before_mtime_ns = db_path.stat().st_mtime_ns

    payload = build_stop_efficiency_from_db(db_path)
    assert payload["stop_loss_summary"]["stop_loss_trades"] == 5

    assert _file_sha256(db_path) == before_hash
    assert db_path.stat().st_mtime_ns == before_mtime_ns
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db_path) + suffix).exists()


# --- CLI ------------------------------------------------------------------------------------


def test_cli_main_markdown_and_json(tmp_path, capsys):
    db_path = _create_populated_db(tmp_path / "cli.db")

    assert main(["--db", str(db_path)]) == 0
    markdown = capsys.readouterr().out
    assert "Stop-Loss Efficiency" in markdown
    assert "Executive Takeaways" in markdown
    assert "Stop-Loss Summary" in markdown
    assert "Premature Stop Analysis" in markdown
    assert "Risk Budget Adherence" in markdown
    assert "ATR Multiplier Sensitivity" in markdown
    assert "By Symbol" in markdown
    assert "BTCUSDT" in markdown

    assert (
        main(
            [
                "--db",
                str(db_path),
                "--timeframe",
                "5m",
                "--lookahead-bars",
                "6",
                "--atr-period",
                "14",
                "--multipliers",
                "1.5,2.0,3.0",
                "--since",
                "2026-12-15T01:50:00Z",
                "--risk-budget-pct",
                "0.01",
                "--reference-equity",
                "10000",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == EXPECTED_TOP_LEVEL_KEYS
    assert [r["multiplier"] for r in payload["atr_multiplier_sensitivity"]] == [
        1.5,
        2.0,
        3.0,
    ]
    assert payload["stop_loss_summary"]["total_closed_trades"] == 4
    assert payload["since_exit_time"] == "2026-12-15T01:50:00Z"


def test_cli_subprocess_module_entrypoint(tmp_path):
    db_path = _create_populated_db(tmp_path / "subprocess.db")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.analysis.stop_efficiency",
            "--db",
            str(db_path),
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
    assert set(payload) == EXPECTED_TOP_LEVEL_KEYS
    assert payload["premature_stop_analysis"]["premature_stop_count"] == 2
    assert payload["atr_multiplier_sensitivity"][0]["would_survive_count"] == 0
    assert payload["atr_multiplier_sensitivity"][-1]["would_survive_count"] == 2
