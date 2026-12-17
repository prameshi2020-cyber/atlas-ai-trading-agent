"""Tests for the offline Monte Carlo & Friction Stress-Test Engine.

Covers: AST import boundary, determinism, permutation invariants,
block-bootstrap risk metrics, friction matrix, meta-labeling cohort
integration, strict read-only SQLite (hash/mtime/sidecar checks) and
fail-closed edge cases.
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

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
STRESS_TEST_PATH = REPO_ROOT / "app" / "analysis" / "stress_test.py"
sys.path.insert(0, str(REPO_ROOT))

from app.analysis import stress_test as st  # noqa: E402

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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def make_trades(pnls, fees=None):
    fees = fees or [abs(p) * 0.01 for p in pnls]
    return [
        {"pnl": p, "fee": f, "entry_time": f"t{i:03d}", "symbol": "TEST"}
        for i, (p, f) in enumerate(zip(pnls, fees))
    ]


MIXED_PNLS = [
    120.0,
    -80.0,
    200.0,
    -150.0,
    90.0,
    -60.0,
    300.0,
    -220.0,
    75.0,
    -95.0,
    180.0,
    -40.0,
    60.0,
    -130.0,
    240.0,
]


def meta_payload(predictions):
    return {"walk_forward": {"predictions": predictions}}


def pred(pnl, accepted, fee=None):
    rec = {
        "pnl": pnl,
        "fee": fee if fee is not None else abs(pnl) * 0.02,
        "accepted": accepted,
        "label": 1,
        "entry_time": f"2026-01-{(abs(int(pnl)) % 28) + 1:02d}T10:00:00",
        "symbol": "BTCUSDT",
    }
    return rec


def run_cohort(trades, **kw):
    return st.run_monte_carlo_stress_test(trades, **kw)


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
    tree = ast.parse(STRESS_TEST_PATH.read_text(encoding="utf-8"))
    imported = _imported_modules(tree)
    for forbidden in FORBIDDEN:
        for name in imported:
            assert name != forbidden and not name.startswith(forbidden + "."), (
                f"stress_test.py imports forbidden module {name!r}"
            )


def test_dynamic_import_calls_absent():
    tree = ast.parse(STRESS_TEST_PATH.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        assert not isinstance(node, (ast.Import, ast.ImportFrom)) or True
        if isinstance(node, ast.Call):
            func = node.func
            name = getattr(func, "id", None) or getattr(func, "attr", None)
            assert name not in ("__import__", "import_module"), (
                f"dynamic import at line {node.lineno}"
            )


# ---------------------------------------------------------------------------
# 2. Determinism
# ---------------------------------------------------------------------------
def test_identical_seed_byte_identical_json():
    a = run_cohort(make_trades(MIXED_PNLS), seed=1234, n_simulations=300)
    b = run_cohort(make_trades(MIXED_PNLS), seed=1234, n_simulations=300)
    ja = json.dumps(a, sort_keys=True, allow_nan=False)
    jb = json.dumps(b, sort_keys=True, allow_nan=False)
    assert ja == jb


def test_different_seed_different_paths():
    trades = make_trades(MIXED_PNLS)
    a = run_cohort(trades, seed=1, n_simulations=300, method="block_bootstrap", block_size=2)
    b = run_cohort(trades, seed=2, n_simulations=300, method="block_bootstrap", block_size=2)
    assert a["monte_carlo"]["final_equity"] != b["monte_carlo"]["final_equity"]
    assert a["monte_carlo"]["max_drawdown_pct"] != b["monte_carlo"]["max_drawdown_pct"]


def test_report_json_is_strict_allow_nan_false():
    report = st.build_report(
        {"baseline_oos": make_trades(MIXED_PNLS)}, n_simulations=200
    )
    json.dumps(report, sort_keys=True, allow_nan=False)  # must not raise


def test_all_numeric_outputs_finite():
    report = st.build_report(
        {"baseline_oos": make_trades(MIXED_PNLS)}, n_simulations=200
    )

    def walk(node):
        if isinstance(node, dict):
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
        elif isinstance(node, float):
            assert node == node and abs(node) != float("inf")

    walk(report)


# ---------------------------------------------------------------------------
# 3. Permutation invariants
# ---------------------------------------------------------------------------
def test_permutation_preserves_final_equity_but_varies_drawdown():
    res = run_cohort(
        make_trades(MIXED_PNLS), method="permutation", seed=7, n_simulations=400
    )
    assert res["status"] == "ok"
    assert res["monte_carlo"]["final_equity"]["mean"] == pytest.approx(
        res["historical"]["final_equity"], abs=1e-9
    )
    # drawdown varies across orderings: worst exceeds median
    dd = res["monte_carlo"]["max_drawdown_pct"]
    assert dd["worst"] > dd["median"]
    assert dd["p99"] >= dd["p95"] >= dd["p90"] >= dd["median"]


# ---------------------------------------------------------------------------
# 4. Block bootstrap & risk metrics
# ---------------------------------------------------------------------------
def test_block_bootstrap_ordering_and_monotonic_risk():
    res = run_cohort(
        make_trades(MIXED_PNLS),
        method="block_bootstrap",
        block_size=3,
        seed=11,
        n_simulations=500,
    )
    fe = res["monte_carlo"]["final_equity"]
    assert fe["p05"] <= fe["median"] <= fe["p95"]
    risks = res["monte_carlo"]["risk_of_drawdown_pct"]
    vals = list(risks.values())
    assert all(0.0 <= v <= 1.0 for v in vals)
    # thresholds are ascending -> probabilities must be monotonically non-increasing
    assert vals[0] >= vals[1] >= vals[2]
    assert 0.0 <= res["monte_carlo"]["risk_of_ruin_pct"] <= 1.0
    assert 0.0 <= res["monte_carlo"]["prob_profitable"] <= 1.0


def test_block_bootstrap_custom_block_size_and_validation():
    res = run_cohort(
        make_trades(MIXED_PNLS),
        method="block_bootstrap",
        block_size=5,
        seed=3,
        n_simulations=200,
    )
    assert res["block_size"] == 5
    with pytest.raises(st.StressTestError):
        run_cohort(make_trades(MIXED_PNLS), block_size=0)
    with pytest.raises(st.StressTestError):
        run_cohort(make_trades(MIXED_PNLS), n_simulations=50)
    with pytest.raises(st.StressTestError):
        run_cohort(make_trades(MIXED_PNLS), method="quantum")
    with pytest.raises(st.StressTestError):
        run_cohort(make_trades(MIXED_PNLS), initial_capital=0.0)


# ---------------------------------------------------------------------------
# 5. Friction stress matrix
# ---------------------------------------------------------------------------
def test_friction_matrix_baseline_exact_and_monotone_reduction():
    trades = make_trades(MIXED_PNLS, fees=[10.0] * len(MIXED_PNLS))
    rows = st.friction_stress_matrix(trades, initial_capital=10_000.0)
    assert [r["fee_multiplier"] for r in rows] == [1.0, 1.5, 2.0, 3.0]
    baseline = sum(MIXED_PNLS)
    assert rows[0]["total_pnl"] == pytest.approx(baseline, abs=1e-9)
    assert rows[0]["extra_fee_drag"] == pytest.approx(0.0, abs=1e-9)
    for prev, nxt in zip(rows, rows[1:]):
        assert nxt["total_pnl"] < prev["total_pnl"]
        assert nxt["extra_fee_drag"] > prev["extra_fee_drag"]
    assert rows[-1]["survives_positive_pnl"] == (rows[-1]["total_pnl"] > 0.0)


def test_friction_matrix_zero_fee_constant():
    trades = make_trades(MIXED_PNLS, fees=[0.0] * len(MIXED_PNLS))
    rows = st.friction_stress_matrix(trades)
    totals = [r["total_pnl"] for r in rows]
    assert all(t == pytest.approx(totals[0], abs=1e-9) for t in totals)


# ---------------------------------------------------------------------------
# 6. Meta-labeling JSON integration
# ---------------------------------------------------------------------------
def test_meta_labeling_cohorts_side_by_side(tmp_path):
    preds = [
        pred(150.0, True),
        pred(-80.0, False),
        pred(220.0, True),
        pred(-60.0, True),
        pred(-90.0, False),
        pred(100.0, True),
    ]
    path = tmp_path / "meta.json"
    path.write_text(json.dumps(meta_payload(preds)), encoding="utf-8")
    cohorts = st.load_trades_from_meta_labeling(str(path))
    assert len(cohorts["baseline_oos"]) == 6
    assert len(cohorts["filtered_oos"]) == 4
    report = st.build_report(cohorts, n_simulations=200, seed=99)
    assert set(report["cohorts"]) == {"baseline_oos", "filtered_oos"}
    # filtered cohort must exclude rejected trades' PnL
    base_total = report["cohorts"]["baseline_oos"]["historical"]["total_pnl"]
    filt_total = report["cohorts"]["filtered_oos"]["historical"]["total_pnl"]
    assert base_total == pytest.approx(sum(p["pnl"] for p in preds), abs=1e-9)
    assert filt_total == pytest.approx(
        sum(p["pnl"] for p in preds if p["accepted"]), abs=1e-9
    )
    # both formats render the comparison
    md = st.format_stress_test_markdown(report)
    js = st.report_to_json(report)
    assert "baseline_oos" in md and "filtered_oos" in md
    assert "baseline_oos" in js and "filtered_oos" in js
    assert "ADVISORY ONLY" in md


def test_meta_labeling_missing_structure_fails_closed(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"nope": 1}), encoding="utf-8")
    with pytest.raises(st.StressTestError):
        st.load_trades_from_meta_labeling(str(bad))
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps(meta_payload([])), encoding="utf-8")
    with pytest.raises(st.StressTestError):
        st.load_trades_from_meta_labeling(str(empty))


# ---------------------------------------------------------------------------
# 7. Strict read-only SQLite & fail-closed
# ---------------------------------------------------------------------------
@pytest.fixture
def journal_db(tmp_path):
    db = tmp_path / "journal.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE trade_journal (id INTEGER PRIMARY KEY, pnl REAL, fee REAL,"
        " entry_time TEXT, symbol TEXT, status TEXT)"
    )
    rows = [
        (120.0, 2.4, "2026-01-01T10:00:00", "BTCUSDT", "CLOSED"),
        (-80.0, 1.6, "2026-01-02T10:00:00", "BTCUSDT", "CLOSED"),
        (200.0, 4.0, "2026-01-03T10:00:00", "BTCUSDT", "CLOSED"),
        (-150.0, 3.0, "2026-01-04T10:00:00", "BTCUSDT", "CLOSED"),
        (90.0, 1.8, "2026-01-05T10:00:00", "BTCUSDT", "OPEN"),  # filtered out
    ]
    conn.executemany(
        "INSERT INTO trade_journal (pnl, fee, entry_time, symbol, status)"
        " VALUES (?,?,?,?,?)",
        rows,
    )
    conn.commit()
    conn.close()
    return db


def _db_state(db: pathlib.Path):
    data = db.read_bytes()
    return hashlib.sha256(data).hexdigest(), os.stat(db).st_mtime_ns


def test_sqlite_read_only_no_mutation_no_sidecars(journal_db, tmp_path):
    sha_before, mtime_before = _db_state(journal_db)
    trades = st.load_trades_from_db(str(journal_db))
    assert len(trades) == 4  # OPEN row excluded
    assert trades[0]["entry_time"] <= trades[-1]["entry_time"]  # ORDER BY ASC
    sha_after, mtime_after = _db_state(journal_db)
    assert sha_after == sha_before
    assert mtime_after == mtime_before
    for suffix in ("-wal", "-shm", "-journal"):
        assert not (tmp_path / ("journal.db" + suffix)).exists()
    # full pipeline over DB cohort keeps the DB untouched
    st.build_report({"baseline_oos": trades}, n_simulations=200)
    assert _db_state(journal_db) == (sha_before, mtime_before)


def test_db_output_and_nan_inputs_fail_closed(tmp_path, journal_db):
    # --output to DB extensions must fail closed: pass a valid trades
    # file so the failure comes from the output path check.
    good = tmp_path / "good.json"
    good.write_text(json.dumps(make_trades([10.0, 20.0])), encoding="utf-8")
    for suffix in (".db", ".sqlite", ".sqlite3"):
        with pytest.raises(st.StressTestError):
            st._write_output(
                "report", str(tmp_path / f"out{suffix}")
            )
    # DB files are also refused as trades inputs.
    with pytest.raises(st.StressTestError):
        st.load_trades_from_file(str(journal_db))
    bad = tmp_path / "nan.json"
    bad.write_text(json.dumps([{"pnl": "not-a-number"}]), encoding="utf-8")
    with pytest.raises(st.StressTestError):
        st.load_trades_from_file(str(bad))
    inf = tmp_path / "inf.json"
    inf.write_text(json.dumps([{"pnl": 1.0}, {"pnl": float("inf")}]), encoding="utf-8")
    # json.load parses Infinity only if allowed; force via repr trick
    with pytest.raises(st.StressTestError):
        st.load_trades_from_file(str(inf))
    with pytest.raises(st.StressTestError):
        st.load_trades_from_file(str(tmp_path / "missing.json"))
    with pytest.raises(st.StressTestError):
        st.load_trades_from_db(str(tmp_path / "no_such.db"))
    neg = tmp_path / "neg.json"
    neg.write_text(json.dumps([{"pnl": 10.0, "fee": -1.0}]), encoding="utf-8")
    with pytest.raises(st.StressTestError):
        st.load_trades_from_file(str(neg))


# ---------------------------------------------------------------------------
# 8. Edge cases + CLI end-to-end
# ---------------------------------------------------------------------------
def test_zero_and_one_trade_insufficient():
    for trades in ([], make_trades([120.0])):
        res = run_cohort(trades)
        assert res["status"] == "insufficient_trades"
        assert res["monte_carlo"] is None
        json.dumps(res, sort_keys=True, allow_nan=False)  # strict-safe


def test_all_wins_profit_factor_none():
    res = run_cohort(make_trades([100.0, 200.0, 50.0]), n_simulations=200)
    assert res["historical"]["profit_factor"] is None
    assert res["status"] == "ok"


def test_all_losses_extreme_but_finite():
    res = run_cohort(make_trades([-100.0, -50.0, -200.0]), n_simulations=200)
    assert res["status"] == "ok"
    assert res["historical"]["profit_factor"] == 0.0
    js = json.dumps(res, sort_keys=True, allow_nan=False)  # finite
    assert "NaN" not in js and "Infinity" not in js
    assert res["monte_carlo"]["prob_profitable"] == 0.0


def test_csv_and_json_trade_log_loading(tmp_path):
    csv_path = tmp_path / "trades.csv"
    lines = ["pnl,fee"] + [f"{p},{abs(p) * 0.01:.2f}" for p in MIXED_PNLS]
    csv_path.write_text("\n".join(lines), encoding="utf-8")
    trades = st.load_trades_from_file(str(csv_path))
    assert len(trades) == len(MIXED_PNLS)
    js_path = tmp_path / "trades.json"
    js_path.write_text(
        json.dumps({"trades": make_trades(MIXED_PNLS)}), encoding="utf-8"
    )
    assert len(st.load_trades_from_file(str(js_path))) == len(MIXED_PNLS)


def test_cli_end_to_end(tmp_path):
    js_path = tmp_path / "trades.json"
    js_path.write_text(json.dumps(make_trades(MIXED_PNLS)), encoding="utf-8")
    out_json = tmp_path / "report.json"
    rc = st.main(
        [
            "--trades-file",
            str(js_path),
            "--format",
            "json",
            "--simulations",
            "200",
            "--seed",
            "5",
            "--output",
            str(out_json),
        ]
    )
    assert rc == 0
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["advisory_only"] is True
    assert payload["execution_authority"] == "none"
    rc2 = st.main(
        [
            "--trades-file",
            str(js_path),
            "--format",
            "markdown",
            "--simulations",
            "200",
            "--seed",
            "5",
        ]
    )
    assert rc2 == 0
    # mutually exclusive inputs rejected
    with pytest.raises(SystemExit):
        st.main(["--trades-file", str(js_path), "--db", "x.db"])


def test_cli_module_execution(tmp_path):
    js_path = tmp_path / "trades.json"
    js_path.write_text(json.dumps(make_trades(MIXED_PNLS)), encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.analysis.stress_test",
            "--trades-file",
            str(js_path),
            "--format",
            "json",
            "--simulations",
            "100",
            "--seed",
            "1",
        ],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["advisory_only"] is True


def test_verify_import_boundary_helper():
    assert st.verify_import_boundary("import socket\nimport numpy") == ["socket"]
    assert st.verify_import_boundary("from app.risk import x") == ["app.risk"]
    assert st.verify_import_boundary("import numpy\nimport json") == []
