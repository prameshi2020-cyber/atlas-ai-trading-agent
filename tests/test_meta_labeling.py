import csv
import hashlib
import json
import math
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

from app.analysis.meta_labeling import (
    DEFAULT_SWEEP_THRESHOLDS,
    FEATURE_NAMES,
    build_meta_labeling_report_from_candles,
    build_meta_labeling_report_from_db,
    format_meta_labeling_markdown,
    main,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS market_candles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume REAL NOT NULL,
            timestamp TEXT NOT NULL,
            UNIQUE(symbol, timeframe, timestamp)
        );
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
        """
    )


def _generate_candles(
    num_candles: int,
    *,
    step_minutes: int = 5,
    mutate_future_after_idx: int | None = None,
) -> list[dict[str, object]]:
    t0 = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
    rows: list[dict[str, object]] = []
    base = 100.0
    for i in range(num_candles):
        ts = (t0 + timedelta(minutes=step_minutes * i)).isoformat()
        wave = math.sin(i / 8.0) * 3.5 + (0.08 * i)
        c = max(20.0, base + wave)
        o = c - 0.15
        h = max(o, c) + 0.5
        l = min(o, c) - 0.5
        if mutate_future_after_idx is not None and i > mutate_future_after_idx:
            o, h, l, c = 9999.0, 12000.0, 1.0, 5000.0
        rows.append(
            {
                "timestamp": ts,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": 10.0,
            }
        )
    return rows


def _populate_synthetic_db(
    path: Path,
    *,
    num_candles: int = 120,
    num_trades: int = 30,
    mutate_future_after_idx: int | None = None,
    all_losses: bool = False,
) -> Path:
    conn = sqlite3.connect(str(path))
    try:
        _create_schema(conn)
        candles = _generate_candles(
            num_candles,
            step_minutes=5,
            mutate_future_after_idx=mutate_future_after_idx,
        )
        for row in candles:
            conn.execute(
                """
                INSERT INTO market_candles (
                    symbol, timeframe, open, high, low, close, volume, timestamp
                ) VALUES ('BTCUSDT', '5m', ?, ?, ?, ?, ?, ?)
                """,
                (row["open"], row["high"], row["low"], row["close"], row["volume"], row["timestamp"]),
            )

        for k in range(num_trades):
            entry_idx = 60 + k
            exit_idx = min(entry_idx + 1, num_candles - 1)
            side = "LONG" if k % 2 == 0 else "SHORT"
            if all_losses:
                pnl = -5.0
            else:
                pnl = 12.0 if side == "LONG" else -8.0
            conn.execute(
                """
                INSERT INTO trade_journal (
                    symbol, side, quantity, entry_price, exit_price,
                    entry_time, exit_time, pnl, fee, status, exit_reason
                ) VALUES ('BTCUSDT', ?, 1.0, 120.0, 122.0, ?, ?, ?, 0.3, 'CLOSED', 'signal')
                """,
                (side, candles[entry_idx]["timestamp"], candles[exit_idx]["timestamp"], pnl),
            )
        conn.commit()
    finally:
        conn.close()
    return path


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_feature_names_non_collinear_with_momentum_10():
    assert "momentum_10" in FEATURE_NAMES
    assert "atr_to_cost_ratio" in FEATURE_NAMES
    assert "atr_pct" not in FEATURE_NAMES
    assert len(FEATURE_NAMES) == len(set(FEATURE_NAMES)) == 6


def test_strict_no_lookahead_future_and_entry_bar_mutation_has_zero_effect(tmp_path):
    db_clean = _populate_synthetic_db(tmp_path / "clean.db", num_candles=120, num_trades=26)
    db_mutated = _populate_synthetic_db(
        tmp_path / "mutated.db",
        num_candles=120,
        num_trades=26,
        mutate_future_after_idx=84,
    )

    rep_clean = build_meta_labeling_report_from_db(db_clean, timeframe="5m", min_train_trades=20)
    rep_mut = build_meta_labeling_report_from_db(db_mutated, timeframe="5m", min_train_trades=20)

    assert rep_clean["walk_forward"]["status"] == "ok"
    assert rep_clean["walk_forward"]["predictions"] == rep_mut["walk_forward"]["predictions"]
    assert rep_clean["walk_forward"]["calibration"] == rep_mut["walk_forward"]["calibration"]
    assert rep_clean["walk_forward"]["feature_weights"] == rep_mut["walk_forward"]["feature_weights"]
    assert rep_clean["walk_forward"]["threshold_sweep"] == rep_mut["walk_forward"]["threshold_sweep"]
    assert rep_clean["advisory_digest"] == rep_mut["advisory_digest"]


def test_strict_read_only_guarantee_across_sources(tmp_path):
    db_path = _populate_synthetic_db(tmp_path / "ro.db", num_candles=220, num_trades=25)
    before_hash = _sha256(db_path)
    before_mtime = db_path.stat().st_mtime_ns

    for src in ("journal", "backtest", "combined"):
        report = build_meta_labeling_report_from_db(
            db_path, timeframe="5m", trade_source=src, min_train_trades=5
        )
        assert report["trade_source"] == src

    assert _sha256(db_path) == before_hash
    assert db_path.stat().st_mtime_ns == before_mtime
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db_path) + suffix).exists()


def test_brier_calibration_and_advisory_digest(tmp_path):
    db_path = _populate_synthetic_db(tmp_path / "cal.db", num_candles=120, num_trades=34)
    rep_cal = build_meta_labeling_report_from_db(
        db_path, timeframe="5m", min_train_trades=12, calibrate_probabilities=True
    )
    rep_raw = build_meta_labeling_report_from_db(
        db_path, timeframe="5m", min_train_trades=12, calibrate_probabilities=False
    )

    wf = rep_cal["walk_forward"]
    cal = wf["calibration"]
    raw_cal = rep_raw["walk_forward"]["calibration"]

    assert cal["method"] == "platt_oof"
    assert raw_cal["method"] == "none"
    assert cal["count"] == wf["oos_trades"] == 22
    assert cal["active_calibrated_steps"] > 0
    assert 0.0 <= cal["brier_score"] <= 1.0
    assert cal["raw_brier_score"] == pytest.approx(raw_cal["brier_score"])
    assert cal["brier_improvement"] == pytest.approx(
        cal["raw_brier_score"] - cal["brier_score"]
    )
    assert cal["brier_skill_score"] == pytest.approx(
        1.0 - (cal["brier_score"] / cal["baseline_brier_score"])
    )
    assert cal["calibration_gap"] == pytest.approx(
        cal["mean_predicted_prob"] - cal["observed_win_rate"]
    )
    assert cal["quality"] in {
        "calibrated_skillful",
        "acceptable_low_skill",
        "uncalibrated_or_noisy",
    }

    # Verify monotonicity guard (platt_a >= 0.05) and raw_p_win auditability
    for pred in wf["predictions"]:
        assert pred["platt_a"] >= 0.05
        assert 0.0 < pred["raw_p_win"] < 1.0
        assert 0.0 < pred["p_win"] < 1.0

    digest = rep_cal["advisory_digest"]
    assert digest["mode"] == "read_only_advisory"
    assert digest["execution_authority"] == "none"
    assert digest["status"] == "ok"
    assert digest["strongest_regime"] in rep_cal["by_regime"]
    assert digest["weakest_regime"] in rep_cal["by_regime"]
    assert digest["top_driver"]["feature"] == wf["feature_weights"][0]["feature"]
    assert len(digest["notes"]) >= 2

    md = format_meta_labeling_markdown(rep_cal, db_path=db_path)
    assert "OOS Probability Calibration (Brier Score)" in md
    assert "Raw Brier" in md
    assert "platt_oof" in md
    assert "Read-Only Advisory Digest" in md

    # Degenerate all-loss OOS cohort: baseline Brier is 0, BSS is None, JSON stays valid
    mono_db = _populate_synthetic_db(
        tmp_path / "mono.db", num_candles=120, num_trades=25, all_losses=True
    )
    mono_rep = build_meta_labeling_report_from_db(mono_db, timeframe="5m", min_train_trades=20)
    mono_cal = mono_rep["walk_forward"]["calibration"]
    assert mono_cal["baseline_brier_score"] == 0.0
    assert mono_cal["brier_skill_score"] is None
    json.dumps(mono_rep, allow_nan=False)


def test_multi_week_csv_and_json_history_files_support(tmp_path):
    candles = _generate_candles(360, step_minutes=60)
    csv_path = tmp_path / "BTCUSDT_1h.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["timestamp", "open", "high", "low", "close", "volume"])
        writer.writeheader()
        writer.writerows(candles)

    json_path = tmp_path / "eth_history.json"
    json_path.write_text(
        json.dumps({"symbol": "ETHUSDT", "candles": candles}),
        encoding="utf-8",
    )

    csv_hash = _sha256(csv_path)
    json_hash = _sha256(json_path)

    rep = build_meta_labeling_report_from_db(
        db_path=None,
        timeframe="1h",
        trade_source="backtest",
        history_files=[csv_path, json_path],
        min_train_trades=6,
    )
    assert rep["db_path"] is None
    assert rep["candle_counts"] == {"BTCUSDT": 360, "ETHUSDT": 360}
    assert rep["backtest_trades"] >= 10
    assert rep["walk_forward"]["status"] == "ok"
    assert _sha256(csv_path) == csv_hash
    assert _sha256(json_path) == json_hash

    md = format_meta_labeling_markdown(rep, db_path=None)
    assert "History files: `2` CSV/JSON file(s)" in md
    assert "BTCUSDT=360, ETHUSDT=360" in md


def test_offline_backtest_source_weights_and_threshold_sweep(tmp_path):
    db_path = _populate_synthetic_db(tmp_path / "bt.db", num_candles=320, num_trades=5)
    rep = build_meta_labeling_report_from_db(
        db_path,
        timeframe="5m",
        trade_source="backtest",
        min_train_trades=4,
        probability_threshold=0.55,
        sweep_thresholds=(0.40, 0.55, 0.70),
    )
    assert rep["trade_source"] == "backtest"
    assert rep["journal_trades"] == 0
    assert rep["backtest_trades"] >= 6
    assert rep["matched_trades"] == rep["backtest_trades"]

    wf = rep["walk_forward"]
    assert wf["status"] == "ok"

    weights = wf["feature_weights"]
    assert len(weights) == len(FEATURE_NAMES)
    assert {w["feature"] for w in weights} == set(FEATURE_NAMES)
    abs_vals = [w["mean_abs_weight"] for w in weights]
    assert abs_vals == sorted(abs_vals, reverse=True)
    for w in weights:
        assert w["total_steps"] == wf["oos_trades"]
        assert 0 <= w["positive_steps"] <= w["total_steps"]

    assert DEFAULT_SWEEP_THRESHOLDS[:2] == (0.30, 0.35)
    sweep = wf["threshold_sweep"]
    assert [row["threshold"] for row in sweep] == [0.40, 0.55, 0.70]
    baseline_wr = wf["baseline_oos"]["win_rate"]
    for row in sweep:
        assert row["edge_vs_prior"] == pytest.approx(row["threshold"] - baseline_wr)
    trade_counts = [row["trades"] for row in sweep]
    assert trade_counts == sorted(trade_counts, reverse=True)
    active_rows = [row for row in sweep if row["is_active"]]
    assert len(active_rows) == 1
    assert active_rows[0]["trades"] == wf["filtered_oos"]["trades"]
    assert active_rows[0]["total_pnl"] == wf["filtered_oos"]["total_pnl"]


def test_empty_and_insufficient_trades_fail_safely(tmp_path):
    bare = tmp_path / "bare.db"
    sqlite3.connect(str(bare)).close()
    empty_rep = build_meta_labeling_report_from_db(bare, timeframe="5m")
    assert empty_rep["total_closed_trades"] == 0
    assert empty_rep["matched_trades"] == 0
    assert empty_rep["walk_forward"]["status"] == "insufficient_trades_for_walk_forward"
    assert empty_rep["walk_forward"]["p_win_distribution"]["count"] == 0
    assert empty_rep["walk_forward"]["calibration"]["quality"] == "insufficient_data"
    assert empty_rep["walk_forward"]["feature_weights"] == []
    assert empty_rep["walk_forward"]["threshold_sweep"] == []
    assert empty_rep["advisory_digest"]["execution_authority"] == "none"

    small = _populate_synthetic_db(tmp_path / "small.db", num_candles=90, num_trades=5)
    small_rep = build_meta_labeling_report_from_db(small, timeframe="5m", min_train_trades=20)
    assert small_rep["matched_trades"] == 5
    assert small_rep["walk_forward"]["status"] == "insufficient_trades_for_walk_forward"
    assert sum(b["trades"] for b in small_rep["by_regime"].values()) == 5


def test_determinism_and_cli_sources(tmp_path, capsys):
    db_path = _populate_synthetic_db(tmp_path / "cli.db", num_candles=240, num_trades=25)
    r1 = build_meta_labeling_report_from_db(db_path, timeframe="5m", trade_source="combined", min_train_trades=10)
    r2 = build_meta_labeling_report_from_db(db_path, timeframe="5m", trade_source="combined", min_train_trades=10)
    assert json.dumps(r1, sort_keys=True) == json.dumps(r2, sort_keys=True)

    md = format_meta_labeling_markdown(r1, db_path=db_path)
    assert "Walk-Forward Feature Weights (Standardized Log-Odds)" in md
    assert "OOS Threshold Sweep" in md
    assert "Read-Only Advisory Digest" in md

    candles = _generate_candles(260, step_minutes=60)
    csv_path = tmp_path / "SOLUSDT_1h.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["timestamp", "open", "high", "low", "close", "volume"])
        writer.writeheader()
        writer.writerows(candles)

    assert main([
        "--history-files", str(csv_path),
        "--timeframe", "1h",
        "--min-train", "4",
        "--no-calibrate",
        "--json",
    ]) == 0
    out_payload = json.loads(capsys.readouterr().out)
    assert out_payload["trade_source"] == "backtest"
    assert out_payload["candle_counts"] == {"SOLUSDT": 260}
    assert out_payload["walk_forward"]["calibration"]["method"] == "none"
    assert "advisory_digest" in out_payload

    proc = subprocess.run(
        [sys.executable, "-m", "app.analysis.meta_labeling", "--db", str(db_path), "--source", "journal", "--json"],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_in_memory_candles_report_is_db_free_and_deterministic():
    candles_btc = pd.DataFrame(_generate_candles(280, step_minutes=60))
    candles_eth = pd.DataFrame(_generate_candles(280, step_minutes=60))

    rep1 = build_meta_labeling_report_from_candles(
        {"BTCUSDT": candles_btc, "ETHUSDT": candles_eth},
        timeframe="1h",
        min_train_trades=6,
    )
    rep2 = build_meta_labeling_report_from_candles(
        {"BTCUSDT": candles_btc, "ETHUSDT": candles_eth},
        timeframe="1h",
        min_train_trades=6,
    )
    assert rep1["db_path"] is None
    assert rep1["history_files"] == []
    assert rep1["trade_source"] == "backtest"
    assert rep1["candle_counts"] == {"BTCUSDT": 280, "ETHUSDT": 280}
    assert rep1["advisory_digest"]["execution_authority"] == "none"
    assert json.dumps(rep1, sort_keys=True, allow_nan=False) == json.dumps(
        rep2, sort_keys=True, allow_nan=False
    )
def _populate_cross_symbol_overlap_db(
    path: Path,
    *,
    spanning_pnl: float,
    missing_exit: bool = False,
) -> Path:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS market_candles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume REAL NOT NULL,
                timestamp TEXT NOT NULL,
                UNIQUE(symbol, timeframe, timestamp)
            );
            CREATE TABLE IF NOT EXISTS trade_journal (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                quantity REAL NOT NULL,
                entry_price REAL NOT NULL,
                exit_price REAL NOT NULL,
                entry_time TEXT NOT NULL,
                exit_time TEXT,
                pnl REAL NOT NULL,
                fee REAL NOT NULL,
                status TEXT NOT NULL,
                exit_reason TEXT
            );
            """
        )
        candles = _generate_candles(120, step_minutes=5)
        for sym in ("BTCUSDT", "ETHUSDT"):
            for row in candles:
                conn.execute(
                    """
                    INSERT INTO market_candles (
                        symbol, timeframe, open, high, low, close, volume, timestamp
                    ) VALUES (?, '5m', ?, ?, ?, ?, ?, ?)
                    """,
                    (sym, row["open"], row["high"], row["low"], row["close"], row["volume"], row["timestamp"]),
                )

        # Closed BTC trades spaced 2 bars apart (strictly non-overlapping).
        btc_bars = [60, 62, 64, 66, 68, 70, 72, 74, 76, 78, 80, 82, 97]
        for k, entry_idx in enumerate(btc_bars):
            side = "LONG" if k % 2 == 0 else "SHORT"
            pnl = 15.0 if k % 2 == 0 else -10.0
            conn.execute(
                """
                INSERT INTO trade_journal (
                    symbol, side, quantity, entry_price, exit_price,
                    entry_time, exit_time, pnl, fee, status, exit_reason
                ) VALUES ('BTCUSDT', ?, 1.0, 100.0, 101.0, ?, ?, ?, 0.3, 'CLOSED', 'signal')
                """,
                (side, candles[entry_idx]["timestamp"], candles[entry_idx + 1]["timestamp"], pnl),
            )

        # Spanning ETH trade entering at bar 71 (inside warmup) and still open until bar 95 (or NULL exit_time).
        eth_exit = None if missing_exit else candles[95]["timestamp"]
        conn.execute(
            """
            INSERT INTO trade_journal (
                symbol, side, quantity, entry_price, exit_price,
                entry_time, exit_time, pnl, fee, status, exit_reason
            ) VALUES ('ETHUSDT', 'LONG', 1.0, 100.0, 102.0, ?, ?, ?, 0.3, 'CLOSED', 'signal')
            """,
            (candles[71]["timestamp"], eth_exit, spanning_pnl),
        )
        conn.commit()
    finally:
        conn.close()
    return path


def test_purge_open_trades_blocks_cross_symbol_and_platt_leakage(tmp_path, capsys):
    db_pos = _populate_cross_symbol_overlap_db(tmp_path / "span_pos.db", spanning_pnl=500.0)
    db_neg = _populate_cross_symbol_overlap_db(tmp_path / "span_neg.db", spanning_pnl=-500.0)

    rep_pos = build_meta_labeling_report_from_db(db_pos, timeframe="5m", min_train_trades=10)
    rep_neg = build_meta_labeling_report_from_db(db_neg, timeframe="5m", min_train_trades=10)

    assert rep_pos["walk_forward"]["purge_open_trades"] is True
    assert rep_pos["walk_forward"]["purged_open_trade_refs"] >= 3

    # Trades at bars 78, 80, 82 are entered while the ETH trade (71..95) is still open.
    preds_pos = rep_pos["walk_forward"]["predictions"][:3]
    preds_neg = rep_neg["walk_forward"]["predictions"][:3]
    assert len(preds_pos) == 3
    for p1, p2 in zip(preds_pos, preds_neg):
        assert p1["raw_p_win"] == p2["raw_p_win"]
        assert p1["p_win"] == p2["p_win"]

    # Legacy purge_open_trades=False reproduces the leakage (proves test sensitivity).
    leg_pos = build_meta_labeling_report_from_db(
        db_pos, timeframe="5m", min_train_trades=10, purge_open_trades=False
    )
    leg_neg = build_meta_labeling_report_from_db(
        db_neg, timeframe="5m", min_train_trades=10, purge_open_trades=False
    )
    assert leg_pos["walk_forward"]["purge_open_trades"] is False
    assert leg_pos["walk_forward"]["purged_open_trade_refs"] == 0
    assert (
        leg_pos["walk_forward"]["predictions"][0]["raw_p_win"]
        != leg_neg["walk_forward"]["predictions"][0]["raw_p_win"]
    )

    # CLI --no-purge flag wiring check.
    assert main(["--db", str(db_pos), "--timeframe", "5m", "--min-train", "10", "--no-purge", "--json"]) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["walk_forward"]["purge_open_trades"] is False


def test_purge_open_trades_missing_exit_time_fails_closed(tmp_path):
    db_pos = _populate_cross_symbol_overlap_db(
        tmp_path / "null_pos.db", spanning_pnl=999.0, missing_exit=True
    )
    db_neg = _populate_cross_symbol_overlap_db(
        tmp_path / "null_neg.db", spanning_pnl=-999.0, missing_exit=True
    )

    rep_pos = build_meta_labeling_report_from_db(db_pos, timeframe="5m", min_train_trades=10)
    rep_neg = build_meta_labeling_report_from_db(db_neg, timeframe="5m", min_train_trades=10)

    assert rep_pos["walk_forward"]["missing_exit_time_trades"] == 1
    assert rep_pos["walk_forward"]["predictions"] == rep_neg["walk_forward"]["predictions"]
    json.dumps(rep_pos, allow_nan=False)
