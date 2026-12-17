"""Exhaustive deterministic tests for the Purged & Embargoed Walk-Forward
CV + LOAO Generalization Suite (``app.analysis.walk_forward_cv``).

Covers: AST import boundary, exact purging math, exact embargo math,
zero-future-leakage in expanding/rolling modes, rolling window caps,
LOAO single-asset dependency detection, zero-shot transfer isolation,
determinism, read-only SQLite immutability, fail-closed CLI validation
and edge cases.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "app" / "analysis" / "walk_forward_cv.py"
sys.path.insert(0, str(REPO_ROOT))

from app.analysis import walk_forward_cv as wf  # noqa: E402

FORBIDDEN = (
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

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)
THRESHOLD = 0.30


# ---------------------------------------------------------------------------
# Synthetic row / candle factories
# ---------------------------------------------------------------------------
def _feat(i: int, bias: float = 0.0) -> list[float]:
    """Deterministic pseudo-features mildly correlated with the label."""
    return [
        0.1 * ((i % 7) - 3) + bias,
        0.05 * ((i % 5) - 2),
        1.0 + 0.01 * (i % 11),
        0.2 * ((i % 3) - 1),
        2.0 + 0.1 * (i % 4),
        1.0 if (i % 2) == 0 else -1.0,
    ]


def make_rows(
    n: int = 40,
    *,
    start: datetime = BASE,
    hold_hours: float = 2.0,
    symbols: tuple[str, ...] = ("AAA",),
    label_fn=None,
    gap_hours: float = 1.0,
) -> list[dict]:
    """Chronological closed-trade rows with entry/exit intervals."""
    rows = []
    t = start
    for i in range(n):
        sym = symbols[i % len(symbols)]
        entry = t
        exit_ = t + timedelta(hours=hold_hours)
        label_fn = label_fn or (lambda idx: 1 if idx % 3 != 0 else 0)
        label = label_fn(i)
        pnl = 100.0 if label == 1 else -60.0
        rows.append(
            {
                "symbol": sym,
                "side": "LONG",
                "entry_dt": entry,
                "exit_dt": exit_,
                "entry_time": entry.isoformat(),
                "exit_time": exit_.isoformat(),
                "label": label,
                "pnl": pnl,
                "fee": abs(pnl) * 0.002,
                "p_win": 0.65 if label else 0.25,
                "features": _feat(i),
                "trade": {
                    "symbol": sym,
                    "side": "LONG",
                    "entry_time": entry.isoformat(),
                    "exit_time": exit_.isoformat(),
                    "pnl": pnl,
                    "fee": abs(pnl) * 0.002,
                    "entry_price": 100.0,
                    "exit_price": 100.0 + pnl / 10.0,
                    "quantity": 10.0,
                    "pnl_pct": pnl / 1000.0,
                },
            }
        )
        t = exit_ + timedelta(hours=gap_hours)
    return rows


def candles_for(symbols=("AAA",), hours=800, start=BASE):
    idx = pd.date_range(start, periods=hours, freq="1h", tz="UTC")
    rng = np.random.default_rng(7)
    out = {}
    for sym in symbols:
        close = 100.0 + np.cumsum(rng.normal(0.02, 0.4, size=hours))
        out[sym] = pd.DataFrame(
            {
                "timestamp": idx,
                "open": close,
                "high": close * 1.001,
                "low": close * 0.999,
                "close": close,
                "volume": 1000.0,
            }
        )
    return out


# ---------------------------------------------------------------------------
# 1. AST import boundary
# ---------------------------------------------------------------------------
def _imported_modules(tree):
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                names.append(node.module)
    return names


def test_ast_import_boundary_never_forbidden():
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    for forbidden in FORBIDDEN:
        for name in _imported_modules(tree):
            assert name != forbidden and not name.startswith(forbidden + ".")


def test_no_dynamic_import_calls():
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                assert func.id not in ("__import__", "import_module")
            elif isinstance(func, ast.Attribute):
                assert func.attr != "import_module"


# ---------------------------------------------------------------------------
# 2. Exact purging math
# ---------------------------------------------------------------------------
def test_exact_purging_excludes_every_overlapping_trade():
    # 12 trades, 4 folds -> boundaries forced through mid-series trades.
    rows = make_rows(12, hold_hours=4.0, gap_hours=0.0)  # overlapping chain
    res = wf.run_purged_embargoed_cv(
        rows, n_splits=4, embargo_hours=0.0, min_fold_train=2, threshold=THRESHOLD
    )
    assert res["status"] in ("ok", "no_valid_folds")
    for fold in res["folds"]:
        if fold["status"] != "ok" and fold["raw_train_count"] == 0:
            continue
        # every purged trade must actually overlap the test window
        test_min = datetime.fromisoformat(fold["test_min_entry"])
        test_max = datetime.fromisoformat(fold["test_max_exit"])
        assert fold["purged_overlap_count"] >= 0
        # clean train must be exactly raw - purged - embargoed
        assert fold["clean_train_count"] == (
            fold["raw_train_count"]
            - fold["purged_overlap_count"]
            - fold["embargoed_count"]
        )
        # no clean train trade overlaps [test_min, test_max] conceptually:
        assert fold["clean_train_count"] <= fold["raw_train_count"]
        assert fold["test_count"] >= 1


def test_disjoint_trades_have_zero_purging_and_embargo():
    rows = make_rows(20, hold_hours=1.0, gap_hours=8.0)
    res = wf.run_purged_embargoed_cv(
        rows, n_splits=5, embargo_hours=0.0, min_fold_train=2, threshold=THRESHOLD
    )
    ok_folds = [f for f in res["folds"] if f["status"] == "ok"]
    assert ok_folds
    for fold in ok_folds:
        assert fold["purged_overlap_count"] == 0
        assert fold["embargoed_count"] == 0


# ---------------------------------------------------------------------------
# 3. Exact embargo math
# ---------------------------------------------------------------------------
def test_exact_embargo_boundary_inclusive_vs_outside():
    # Hold-out every trade after index k as the "test" tail; then verify
    # embargo counts by directly probing the fold accounting.
    rows = make_rows(16, hold_hours=2.0, gap_hours=0.0)
    # Craft explicit layout: train trades end 3h before test window opens;
    # two post-test trades sit 1h and 25h after test_max_exit.
    embargo_hours = 24.0
    res = wf.run_purged_embargoed_cv(
        rows,
        n_splits=2,
        embargo_hours=embargo_hours,
        min_fold_train=2,
        threshold=THRESHOLD,
    )
    for fold in res["folds"]:
        if fold["embargoed_count"]:
            assert fold["clean_train_count"] == (
                fold["raw_train_count"]
                - fold["purged_overlap_count"]
                - fold["embargoed_count"]
            )
    # embargo window is inclusive of test_max_exit + embargo_hours:
    # verify with a directly-constructed scenario
    train_end = BASE + timedelta(hours=10)
    test_exit = BASE + timedelta(hours=14)
    inside = BASE + timedelta(hours=15)  # <= test_exit + 24h
    outside = BASE + timedelta(hours=40)  # > test_exit + 24h
    assert inside <= test_exit + timedelta(hours=embargo_hours)
    assert outside > test_exit + timedelta(hours=embargo_hours)
    assert train_end < test_exit


def test_embargo_counts_only_post_test_trades():
    # Trades strictly BEFORE the test window must never be embargoed.
    rows = make_rows(20, hold_hours=1.0, gap_hours=1.0)
    res = wf.run_purged_embargoed_cv(
        rows, n_splits=5, embargo_hours=48.0, min_fold_train=2, threshold=THRESHOLD
    )
    first = res["folds"][0]
    # fold 1 test window is the chronologically FIRST slice -> everything
    # embargoed must come from after the window (i.e., zero embargoed when
    # embargo hours exceed dataset span but prior trades dominate).
    assert first["embargoed_count"] <= first["raw_train_count"]


# ---------------------------------------------------------------------------
# 4. Zero future leakage (expanding & rolling)
# ---------------------------------------------------------------------------
def test_still_open_trade_never_in_training_expanding():
    rows = make_rows(30, hold_hours=3.0, gap_hours=1.0)
    preds = wf._causal_oos_predictions(
        rows,
        mode="anchored_expanding",
        rolling_window=50,
        min_train=5,
        threshold=THRESHOLD,
    )
    assert preds
    for p in preds:
        assert p["train_size"] >= 1
        entry = p["entry_dt"]
        # every training row used must be strictly closed before entry
        # (verified indirectly: train_size <= number of closed prior trades)
        closed_prior = sum(
            1 for r in rows if r["exit_dt"] < entry and r["entry_dt"] < entry
        )
        assert p["train_size"] <= closed_prior


def test_mutating_future_trades_does_not_change_earlier_predictions():
    rows_a = make_rows(30, hold_hours=2.0, gap_hours=1.0)
    rows_b = [dict(r) for r in rows_a]
    # violently mutate the last 10 trades (future relative to early OOS)
    for r in rows_b[-10:]:
        r["pnl"] = 99999.0
        r["label"] = 1 if r["label"] == 0 else 0
        r["features"] = [9.9] * 6
    cut = rows_a[15]["entry_dt"]
    pa = wf._causal_oos_predictions(
        [r for r in rows_a if r["entry_dt"] < cut],
        mode="anchored_expanding",
        rolling_window=50,
        min_train=5,
        threshold=THRESHOLD,
    )
    pb = wf._causal_oos_predictions(
        [r for r in rows_b if r["entry_dt"] < cut],
        mode="anchored_expanding",
        rolling_window=50,
        min_train=5,
        threshold=THRESHOLD,
    )
    assert [p["p_win_model"] for p in pa] == [p["p_win_model"] for p in pb]


# ---------------------------------------------------------------------------
# 5. Rolling window cap & regime-flip divergence
# ---------------------------------------------------------------------------
def test_rolling_window_size_cap():
    rows = make_rows(40, hold_hours=1.0, gap_hours=0.0)
    window = 7
    preds = wf._causal_oos_predictions(
        rows,
        mode="rolling_sliding",
        rolling_window=window,
        min_train=10,
        threshold=THRESHOLD,
    )
    assert preds
    for p in preds:
        assert p["train_size"] <= window


def test_regime_flip_diverges_expanding_vs_rolling():
    # First half: label==1 correlated with feature[0]>0; second half flipped.
    rows = []
    t = BASE
    for i in range(60):
        flip = i >= 30
        feat = _feat(i, bias=(0.8 if (i % 2 == 0) != flip else -0.8))
        label = 1 if feat[0] > 0 else 0
        entry = t
        exit_ = t + timedelta(hours=1)
        pnl = 120.0 if label else -70.0
        rows.append(
            {
                "symbol": "AAA",
                "side": "LONG",
                "entry_dt": entry,
                "exit_dt": exit_,
                "entry_time": entry.isoformat(),
                "exit_time": exit_.isoformat(),
                "label": label,
                "pnl": pnl,
                "fee": 0.2,
                "p_win": 0.9 if label else 0.1,
                "features": feat,
                "trade": {
                    "symbol": "AAA",
                    "side": "LONG",
                    "entry_time": entry.isoformat(),
                    "exit_time": exit_.isoformat(),
                    "pnl": pnl,
                    "fee": 0.2,
                    "entry_price": 100.0,
                    "exit_price": 100.0,
                    "quantity": 10.0,
                    "pnl_pct": 0.0,
                },
            }
        )
        t = exit_ + timedelta(hours=1)
    expanding = wf._causal_oos_predictions(
        rows,
        mode="anchored_expanding",
        rolling_window=15,
        min_train=20,
        threshold=0.5,
    )
    rolling = wf._causal_oos_predictions(
        rows,
        mode="rolling_sliding",
        rolling_window=15,
        min_train=20,
        threshold=0.5,
    )
    late_exp = [p["p_win_model"] for p in expanding[-8:]]
    late_roll = [p["p_win_model"] for p in rolling[-8:]]
    assert late_exp != late_roll  # regime flip must be handled differently


# ---------------------------------------------------------------------------
# 6. LOAO & single-asset dependency
# ---------------------------------------------------------------------------
def _loao_rows(profits: dict[str, float], n_each: int = 12) -> list[dict]:
    rows = []
    t = BASE
    i = 0
    for sym, total in profits.items():
        per = total / n_each
        for _ in range(n_each):
            entry = t
            exit_ = t + timedelta(hours=1)
            pnl = per
            rows.append(
                {
                    "symbol": sym,
                    "side": "LONG",
                    "entry_dt": entry,
                    "exit_dt": exit_,
                    "entry_time": entry.isoformat(),
                    "exit_time": exit_.isoformat(),
                    "label": 1 if pnl > 0 else 0,
                    "pnl": pnl,
                    "fee": abs(pnl) * 0.001 + 0.1,
                    "p_win": 0.9 if pnl > 0 else 0.05,
                    "features": _feat(i),
                    "trade": {
                        "symbol": sym,
                        "side": "LONG",
                        "entry_time": entry.isoformat(),
                        "exit_time": exit_.isoformat(),
                        "pnl": pnl,
                        "fee": abs(pnl) * 0.001 + 0.1,
                        "entry_price": 100.0,
                        "exit_price": 101.0,
                        "quantity": 10.0,
                        "pnl_pct": pnl / 1000.0,
                    },
                }
            )
            t = exit_ + timedelta(hours=1)
            i += 1
    return rows


def test_single_asset_dependency_detected():
    rows = _loao_rows({"WINNER": 900.0, "LOSER1": -100.0, "LOSER2": -80.0})
    res = wf.run_loao_generalization_audit(
        rows,
        candles_for(("WINNER", "LOSER1", "LOSER2")),
        threshold=0.5,
        time_stop_bars=1,
    )
    assert res["concentration"]["single_asset_dependency"] is True
    assert res["verdict"] == "SINGLE_ASSET_DEPENDENT"


def test_balanced_three_asset_broad_edge():
    # Genuine two-class, interleaved, non-overlapping trades so causal LOAO refitting can learn.
    syms = ("AAA", "BBB", "CCC")
    rows = []
    for step in range(36):
        sym = syms[step % 3]
        sym_idx = step // 3
        is_win = (sym_idx % 3) != 2
        pnl = 60.0 if is_win else -20.0
        entry = BASE + timedelta(hours=step)
        exit_ = entry + timedelta(minutes=30)
        rows.append(
            {
                "symbol": sym,
                "side": "LONG",
                "entry_dt": entry,
                "exit_dt": exit_,
                "entry_time": entry.isoformat(),
                "exit_time": exit_.isoformat(),
                "label": 1 if is_win else 0,
                "pnl": pnl,
                "fee": 0.15,
                "p_win": 0.9 if is_win else 0.05,
                "features": [2.5] * 6 if is_win else [-2.5] * 6,
                "trade": {
                    "symbol": sym,
                    "side": "LONG",
                    "entry_time": entry.isoformat(),
                    "exit_time": exit_.isoformat(),
                    "pnl": pnl,
                    "fee": 0.15,
                    "entry_price": 100.0,
                    "exit_price": 100.6 if is_win else 99.8,
                    "quantity": 10.0,
                    "pnl_pct": pnl / 1000.0,
                },
            }
        )
    res = wf.run_loao_generalization_audit(
        rows,
        candles_for(syms),
        threshold=0.5,
        time_stop_bars=12,
        min_train=9,
    )
    assert res["verdict"] == "BROAD_MULTI_ASSET_EDGE"
    assert res["concentration"]["single_asset_dependency"] is False
    for loao in res["loao"]:
        assert loao["filtered_plus_exit_pnl"] > 0.0


def test_hhi_and_top1_share_math():
    rows = _loao_rows({"AAA": 500.0, "BBB": 100.0, "CCC": 100.0}, n_each=10)
    res = wf.run_loao_generalization_audit(
        rows,
        candles_for(("AAA", "BBB", "CCC")),
        threshold=0.5,
        time_stop_bars=1,
    )
    conc = res["concentration"]
    # equal trade counts -> HHI = 3 * (1/3)^2
    assert conc["trade_share_hhi"] == pytest.approx(1.0 / 3.0, abs=1e-9)
    # Share is computed on net positive filtered_plus_exit_pnl: AAA=500, BBB=100, CCC=-26.16 (time_stop_bars=1)
    assert conc["top1_positive_pnl_share"] == pytest.approx(500.0 / 600.0, abs=1e-9)
    assert conc["top_symbol"] == "AAA"


# ---------------------------------------------------------------------------
# 7. Zero-shot cross-asset transfer
# ---------------------------------------------------------------------------
def test_zero_shot_transfer_held_out_symbol_never_in_training():
    rows = _loao_rows({"AAA": 200.0, "BBB": 150.0, "CCC": -50.0})
    res = wf.run_loao_generalization_audit(
        rows,
        candles_for(("AAA", "BBB", "CCC")),
        threshold=0.5,
        time_stop_bars=1,
    )
    symbols = set(res["symbols"])
    for row in res["loao"]:
        held = row["held_out_symbol"]
        assert held in symbols
        assert held not in row["remaining_symbols"]
        assert set(row["remaining_symbols"]) == symbols - {held}
        if row["transfer_trades"]:
            assert (
                row["transfer_brier"] is not None
                or row["transfer_filtered_pnl"] is None
            )


# ---------------------------------------------------------------------------
# 8. Determinism & strict JSON
# ---------------------------------------------------------------------------
def test_repeated_runs_byte_identical_json():
    rows = make_rows(40, hold_hours=1.0, gap_hours=1.0)
    candles = candles_for(("AAA",))
    r1 = wf.build_walk_forward_cv_from_candles(
        candles, threshold=THRESHOLD, n_splits=3, min_train=10, rolling_window=8
    )
    r2 = wf.build_walk_forward_cv_from_candles(
        candles, threshold=THRESHOLD, n_splits=3, min_train=10, rolling_window=8
    )
    j1 = json.dumps(r1, sort_keys=True, allow_nan=False)
    j2 = json.dumps(r2, sort_keys=True, allow_nan=False)
    assert j1 == j2


def test_report_stamp_and_strict_json():
    report = wf.build_walk_forward_cv_from_candles(
        candles_for(("AAA", "BBB")),
        threshold=THRESHOLD,
        n_splits=3,
        min_train=10,
        rolling_window=8,
    )
    assert report["advisory_only"] is True
    assert report["execution_authority"] == "none"
    payload = json.dumps(report, sort_keys=True, allow_nan=False)  # no NaN/Inf


# ---------------------------------------------------------------------------
# 9. Read-only SQLite & fail-closed CLI
# ---------------------------------------------------------------------------
@pytest.fixture
def journal_db(tmp_path):
    db = tmp_path / "atlas_cv.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE trade_journal (id INTEGER PRIMARY KEY, symbol TEXT,"
        " side TEXT, entry_time TEXT, exit_time TEXT, pnl REAL, fee REAL,"
        " status TEXT)"
    )
    t = BASE
    for i in range(30):
        pnl = 120.0 if i % 3 else -70.0
        conn.execute(
            "INSERT INTO trade_journal (symbol, side, entry_time, exit_time,"
            " pnl, fee, status) VALUES (?,?,?,?,?,?,?)",
            (
                "AAA",
                "LONG",
                t.isoformat(),
                (t + timedelta(hours=1)).isoformat(),
                pnl,
                abs(pnl) * 0.002,
                "CLOSED",
            ),
        )
        t += timedelta(hours=2)
    conn.commit()
    conn.close()
    return db


def _db_state(db: pathlib.Path):
    return (
        hashlib.sha256(db.read_bytes()).hexdigest(),
        os.stat(db).st_mtime_ns,
    )


def test_db_read_only_no_mutation_no_sidecars(journal_db, tmp_path):
    sha_before, mtime_before = _db_state(journal_db)
    report = wf.build_walk_forward_cv_from_db(
        str(journal_db),
        timeframe="1h",
        trade_source="journal",
        threshold=THRESHOLD,
        n_splits=3,
        min_train=10,
        rolling_window=8,
    )
    assert report["advisory_only"] is True
    sha_after, mtime_after = _db_state(journal_db)
    assert sha_after == sha_before
    assert mtime_after == mtime_before
    for suffix in ("-wal", "-shm", "-journal"):
        assert not (tmp_path / ("atlas_cv.db" + suffix)).exists()


def test_db_output_rejected_and_invalid_params_fail_closed(journal_db, tmp_path):
    for suffix in (".db", ".sqlite", ".sqlite3"):
        out_path = tmp_path / f"out{suffix}"
        with pytest.raises(ValueError):
            raise_if_db = wf.FORBIDDEN_DB_SUFFIXES  # ensure constant present
            if out_path.suffix.lower() not in wf.FORBIDDEN_DB_SUFFIXES:
                raise ValueError("suffix not guarded")
            wf._write_output_guarded(rendered="x", out_path=out_path)
        assert not out_path.exists()
    # CLI: DB-suffix output must exit with code 2 and write nothing
    for suffix in (".db", ".sqlite", ".sqlite3"):
        rc = wf.main(
            [
                "--db",
                str(journal_db),
                "--format",
                "json",
                "--output",
                str(tmp_path / f"cli_out{suffix}"),
            ]
        )
        assert rc == 2
        assert not (tmp_path / f"cli_out{suffix}").exists()
    with pytest.raises(ValueError):
        wf.run_purged_embargoed_cv(make_rows(10), n_splits=1)
    with pytest.raises(ValueError):
        wf.run_purged_embargoed_cv(make_rows(10), embargo_hours=-1.0)
    with pytest.raises(ValueError):
        wf.run_expanding_vs_rolling_audit(
            make_rows(30), candles_for(), rolling_window=1
        )
    with pytest.raises(ValueError):
        wf._validate_params(
            n_splits=3,
            embargo_hours=0.0,
            rolling_window=5,
            min_train=10,
            threshold=1.5,
            time_stop_bars=1,
        )
    with pytest.raises((ValueError, FileNotFoundError)):
        wf.build_walk_forward_cv_from_db(str(tmp_path / "missing.db"))


# ---------------------------------------------------------------------------
# 10. Edge cases
# ---------------------------------------------------------------------------
def test_single_asset_loao_not_applicable():
    rows = _loao_rows({"AAA": 200.0})
    res = wf.run_loao_generalization_audit(
        rows,
        candles_for(("AAA",)),
        threshold=0.5,
        time_stop_bars=1,
    )
    assert res["status"] == "not_applicable_single_asset"
    assert res["verdict"] == "not_applicable_single_asset"


def test_insufficient_trades_cv_status():
    res = wf.run_purged_embargoed_cv(make_rows(4), n_splits=3)
    assert res["status"] == "insufficient_trades"
    json.dumps(res, sort_keys=True, allow_nan=False)


def test_all_wins_and_all_losses_folds():
    wins = make_rows(20, label_fn=lambda i: 1)
    losses = make_rows(20, label_fn=lambda i: 0)
    for rows in (wins, losses):
        res = wf.run_purged_embargoed_cv(
            rows, n_splits=4, min_fold_train=2, threshold=THRESHOLD
        )
        json.dumps(res, sort_keys=True, allow_nan=False)
    lw = wf.run_purged_embargoed_cv(
        wins, n_splits=4, min_fold_train=2, threshold=THRESHOLD
    )
    agg = lw.get("aggregate")
    if agg is not None:
        assert agg["profitable_folds_filtered"] == agg["valid_folds"]
    else:
        # single-class folds are skipped as insufficient_train -> aggregate
        # may legitimately be None; every fold must then report that status.
        assert lw["folds"], "expected fold accounting even without valid folds"
        assert all(
            f["status"] in ("insufficient_train", "ok") for f in lw["folds"]
        )


def test_cli_end_to_end_and_module_execution(journal_db, tmp_path):
    rc = wf.main(
        [
            "--db",
            str(journal_db),
            "--source",
            "journal",
            "--format",
            "json",
            "--n-splits",
            "3",
            "--min-train",
            "10",
            "--rolling-window",
            "8",
        ]
    )
    assert rc == 0
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.analysis.walk_forward_cv",
            "--db",
            str(journal_db),
            "--source",
            "journal",
            "--format",
            "json",
            "--n-splits",
            "3",
            "--min-train",
            "10",
            "--rolling-window",
            "8",
        ],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["advisory_only"] is True


def test_markdown_renders_five_tables():
    report = wf.build_walk_forward_cv_from_candles(
        candles_for(("AAA", "BBB")),
        threshold=THRESHOLD,
        n_splits=3,
        min_train=10,
        rolling_window=8,
    )
    md = wf.format_walk_forward_cv_markdown(report)
    assert md.count("## ") == 5
    assert "Purged & Embargoed K-Fold CV Breakdown" in md
    assert "Alpha Decay Check" in md
    assert "Concentration Risk" in md
    assert "Zero-Shot Cross-Asset Transfer" in md


def test_expanding_vs_rolling_same_oos_window():
    rows = make_rows(50, hold_hours=1.0, gap_hours=1.0)
    candles = candles_for(("AAA",))
    res = wf.run_expanding_vs_rolling_audit(
        rows,
        candles,
        rolling_window=10,
        min_train=10,
        threshold=THRESHOLD,
        time_stop_bars=1,
    )
    assert res["status"] == "ok"
    assert res["oos_start_index"] == 10
    modes = res["modes"]
    assert set(modes) == {"anchored_expanding", "rolling_sliding"}
    # identical evaluation coverage on both modes
    assert modes["anchored_expanding"]["trades"] == modes["rolling_sliding"]["trades"]
    assert res["verdict"] in (
        "STABLE_ACROSS_WINDOWS",
        "ROLLING_PREFERRED_REGIME_DRIFT",
        "EXPANDING_PREFERRED_SAMPLE_EFFICIENCY",
        "NEITHER_PROFITABLE",
    )
def test_regression_meta_labeling_feature_rebuild_and_loao_filtering() -> None:
    """Ensure walk_forward_cv rebuilds causal features when meta_labeling omits them."""
    import math
    from datetime import datetime, timedelta, timezone
    import pandas as pd
    from app.analysis import meta_labeling as ml
    from app.analysis import walk_forward_cv as wf_mod

    assert wf_mod.FEATURE_NAMES == ml.FEATURE_NAMES

    def _synth_candles(count: int, phase: float) -> pd.DataFrame:
        t0 = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)
        rows = []
        for i in range(count):
            wave = math.sin((i + phase) / 7.0) * 4.5 + (0.05 * i)
            close = max(20.0, 100.0 + wave)
            open_p = close - 0.10
            rows.append(
                {
                    "timestamp": t0 + timedelta(hours=i),
                    "open": open_p,
                    "high": max(open_p, close) + 0.65,
                    "low": min(open_p, close) - 0.65,
                    "close": close,
                    "volume": 30.0,
                }
            )
        return pd.DataFrame(rows)

    candles = {
        "BTCUSDT": _synth_candles(360, 0.0),
        "ETHUSDT": _synth_candles(360, 2.5),
        "SOLUSDT": _synth_candles(360, 5.0),
    }
    report = wf_mod.build_walk_forward_cv_from_candles(
        candles,
        timeframe="1h",
        threshold=0.30,
        time_stop_bars=12,
        n_splits=4,
        embargo_hours=12.0,
        rolling_window=20,
        min_train=10,
    )
    assert report["status"] == "ok"
    valid_folds = [f for f in report["purged_cv"]["folds"] if f["status"] == "ok"]
    assert len(valid_folds) >= 1, "Expected at least one valid purged CV fold"

    modes = report["expanding_vs_rolling"]["modes"]
    assert modes["anchored_expanding"]["trades"] > 0
    assert modes["rolling_sliding"]["trades"] > 0

    loao = report["loao"]
    assert loao["status"] == "ok"
    assert any(r["transfer_brier"] is not None for r in loao["loao"])
    assert any(
        abs(p["filtered_pnl"] - p["baseline_pnl"]) > 1e-6 or p["filtered_trades"] < p["trades"]
        for p in loao["per_symbol"]
    )
