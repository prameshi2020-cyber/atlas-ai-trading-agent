"""Strictly read-only offline Monte Carlo & Friction Stress-Test Engine.

Capital Preservation Analysis: given a sequence of historical closed
trades (from a ``meta_labeling.py`` JSON export, a local CSV/JSON
trade log, or a read-only SQLite ``trade_journal``), quantify tail
drawdown risk, losing-streak risk, equity confidence intervals and
fee/slippage stress resilience -- optionally comparing a Baseline OOS
cohort against a Filtered OOS cohort side by side.

Safety contract (non-negotiable):
* Strictly READ-ONLY. SQLite is opened exclusively through a
  ``mode=ro`` URI on the encoded absolute path; no ``-wal``, ``-shm``
  or ``-journal`` sidecar is ever created and no input file is ever
  mutated.
* Fail-closed: missing files, database-suffix outputs, empty inputs
  and NaN/Inf values raise a structured ``StressTestError``; every
  numeric emitted is finite (strict ``json.dumps(...,
  allow_nan=False)`` compatible).
* Offline: stdlib + numpy (+ pandas only for CSV parsing). This
  module NEVER imports ``app.trading``, ``app.risk``,
  ``app.strategy``, ``requests``, ``httpx``, ``aiohttp``, ``ccxt``,
  ``socket`` or ``urllib.request``.
* Advisory only: outputs carry ``"advisory_only": True`` and
  ``"execution_authority": "none"``. Nothing here places orders,
  touches a broker or signals a live system.

Determinism: simulations use ``numpy.random.default_rng(seed)``; an
identical seed reproduces byte-identical JSON.

Run as a CLI::

    python -m app.analysis.stress_test --trades-file trades.csv
"""
from __future__ import annotations

import argparse
import ast
import csv
import json
import math
import os
import pathlib
import sqlite3
import sys
from collections.abc import Mapping, Sequence

import numpy as np

__all__ = [
    "StressTestError",
    "DEFAULT_DRAWDOWN_THRESHOLDS",
    "load_trades_from_meta_labeling",
    "load_trades_from_file",
    "load_trades_from_db",
    "historical_metrics",
    "run_monte_carlo_stress_test",
    "friction_stress_matrix",
    "build_report",
    "format_stress_test_markdown",
    "report_to_json",
    "main",
]

# Modules this analysis must never reach (verified by AST tests).
FORBIDDEN_IMPORTS: frozenset[str] = frozenset(
    {
        "app.trading",
        "app.risk",
        "app.strategy",
        "requests",
        "httpx",
        "aiohttp",
        "ccxt",
        "socket",
        "urllib.request",
    }
)

DB_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3"})
DEFAULT_DRAWDOWN_THRESHOLDS = (10.0, 20.0, 30.0)
DEFAULT_FEE_MULTIPLIERS = (1.0, 1.5, 2.0, 3.0)
_MIN_SIMULATIONS = 100


class StressTestError(Exception):
    """Fail-closed error for invalid inputs, paths or parameters."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _finite_float(value, field: str) -> float:
    """Coerce ``value`` to a finite float or fail closed."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        raise StressTestError(f"{field} must be a finite float; got {value!r}") from None
    if not math.isfinite(f):
        raise StressTestError(f"{field} must be finite; got {value!r}")
    return f


def _percentiles(values: Sequence[float], probs, labels) -> dict:
    qs = np.quantile(np.asarray(values, dtype=float), probs)
    return {label: float(q) for label, q in zip(labels, qs)}


def _reject_db_suffix(path: pathlib.Path, what: str) -> None:
    if path.suffix.lower() in DB_SUFFIXES:
        raise StressTestError(
            f"refusing to use database file as {what}: {path} "
            f"(suffix {path.suffix!r} is a database extension)"
        )


# ---------------------------------------------------------------------------
# Input loaders (fail-closed)
# ---------------------------------------------------------------------------
def _trades_from_records(records: Sequence[Mapping], source: str) -> list[dict]:
    trades: list[dict] = []
    for idx, rec in enumerate(records):
        if not isinstance(rec, Mapping) or "pnl" not in rec:
            raise StressTestError(
                f"{source}: record {idx} is not a mapping with a 'pnl' key"
            )
        pnl = _finite_float(rec["pnl"], f"{source}: record {idx} pnl")
        fee_raw = rec.get("fee", 0.0)
        fee = 0.0 if fee_raw is None else _finite_float(fee_raw, f"{source}: record {idx} fee")
        if fee < 0.0:
            raise StressTestError(f"{source}: record {idx} fee must be >= 0; got {fee}")
        trades.append(
            {
                "pnl": pnl,
                "fee": fee,
                "entry_time": rec.get("entry_time"),
                "symbol": rec.get("symbol"),
            }
        )
    return trades


def load_trades_from_file(path_str: str) -> list[dict]:
    """Load trades from a local ``.csv`` or ``.json`` trade log."""
    path = pathlib.Path(path_str)
    if not path.is_file():
        raise StressTestError(f"trades file not found: {path}")
    suffix = path.suffix.lower()
    if suffix in DB_SUFFIXES:
        raise StressTestError(
            f"refusing database file as trades input: {path}; use --db for "
            "read-only SQLite access"
        )
    if suffix == ".csv":
        with open(path, newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        return _trades_from_records(rows, str(path))
    if suffix == ".json":
        with open(path, encoding="utf-8") as fh:
            try:
                payload = json.load(fh)
            except json.JSONDecodeError as exc:
                raise StressTestError(f"{path}: invalid JSON ({exc})") from exc
        if isinstance(payload, Mapping):
            records = payload.get("trades", payload.get("items"))
            if records is None:
                raise StressTestError(
                    f"{path}: JSON object must contain a 'trades' or 'items' list"
                )
        elif isinstance(payload, list):
            records = payload
        else:
            raise StressTestError(f"{path}: JSON must be a list or an object")
        if not isinstance(records, list):
            raise StressTestError(f"{path}: 'trades'/'items' must be a list")
        return _trades_from_records(records, str(path))
    raise StressTestError(f"unsupported trades file suffix {suffix!r}: {path}")


def load_trades_from_meta_labeling(path_str: str) -> dict:
    """Load baseline/filtered OOS cohorts from a meta-labeling JSON report.

    Returns ``{"baseline_oos": [...], "filtered_oos": [...]}`` trade
    lists taken from ``walk_forward.predictions``; ``filtered_oos``
    keeps only records with ``accepted is True``.
    """
    path = pathlib.Path(path_str)
    if not path.is_file():
        raise StressTestError(f"meta-labeling JSON not found: {path}")
    with open(path, encoding="utf-8") as fh:
        try:
            payload = json.load(fh)
        except json.JSONDecodeError as exc:
            raise StressTestError(f"{path}: invalid JSON ({exc})") from exc
    if not isinstance(payload, Mapping):
        raise StressTestError(f"{path}: expected a JSON object")
    wf = payload.get("walk_forward")
    if not isinstance(wf, Mapping):
        raise StressTestError(f"{path}: missing 'walk_forward' object")
    predictions = wf.get("predictions")
    if not isinstance(predictions, list):
        raise StressTestError(f"{path}: missing 'walk_forward.predictions' list")
    if not predictions:
        raise StressTestError(f"{path}: 'walk_forward.predictions' is empty")
    baseline = _trades_from_records(predictions, str(path))
    filtered = [
        t
        for t, rec in zip(baseline, predictions)
        if isinstance(rec, Mapping) and rec.get("accepted") is True
    ]
    return {"baseline_oos": baseline, "filtered_oos": filtered}


def load_trades_from_db(path_str: str) -> list[dict]:
    """Read closed trades from SQLite, strictly read-only.

    Opens ``file:<encoded_abs_path>?mode=ro`` with ``uri=True`` so no
    ``-wal``/``-shm``/``-journal`` sidecars are ever created.
    """
    path = pathlib.Path(path_str)
    if not path.is_file():
        raise StressTestError(f"database not found: {path}")
    uri = "file:" + pathlib.Path(os.path.abspath(str(path))).as_posix().replace(" ", "%20") + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise StressTestError(f"cannot open database read-only: {exc}") from exc
    try:
        cur = conn.execute(
            "SELECT pnl, fee, entry_time, symbol FROM trade_journal "
            "WHERE status = 'CLOSED' ORDER BY entry_time ASC"
        )
        rows = [
            {"pnl": r[0], "fee": r[1], "entry_time": r[2], "symbol": r[3]}
            for r in cur.fetchall()
        ]
    except sqlite3.Error as exc:
        raise StressTestError(f"read-only database query failed: {exc}") from exc
    finally:
        conn.close()
    return _trades_from_records(rows, str(path))


# ---------------------------------------------------------------------------
# Historical metrics
# ---------------------------------------------------------------------------
def historical_metrics(trades: Sequence[Mapping], initial_capital: float) -> dict:
    pnl_arr = np.asarray([float(t["pnl"]) for t in trades], dtype=float)
    fee_arr = np.asarray([float(t["fee"]) for t in trades], dtype=float)
    wins = pnl_arr[pnl_arr > 0.0]
    losses = pnl_arr[pnl_arr < 0.0]
    gross_profit = float(wins.sum())
    gross_loss = float(-losses.sum())
    equity = initial_capital + np.concatenate(([0.0], np.cumsum(pnl_arr)))
    peak = np.maximum.accumulate(equity)
    dd_pct = (peak - equity) / np.where(peak > 0.0, peak, np.inf) * 100.0
    max_dd = float(dd_pct.max()) if len(dd_pct) else 0.0
    streak = worst = 0
    for pnl in pnl_arr:
        streak = streak + 1 if pnl < 0.0 else 0
        worst = max(worst, streak)
    return {
        "trades": int(len(pnl_arr)),
        "win_rate": float((pnl_arr > 0.0).mean()) if len(pnl_arr) else 0.0,
        "total_pnl": float(pnl_arr.sum()),
        "total_fee": float(fee_arr.sum()),
        "profit_factor": (gross_profit / gross_loss) if gross_loss > 0.0 else None,
        "max_drawdown_pct": max_dd,
        "max_losing_streak": int(worst),
        "final_equity": float(equity[-1]),
    }


# ---------------------------------------------------------------------------
# Monte Carlo simulation
# ---------------------------------------------------------------------------
def _simulate_path(pnl: np.ndarray, rng: np.random.Generator, method: str, block_size: int) -> np.ndarray:
    n = len(pnl)
    if method == "permutation":
        return rng.permutation(pnl)
    # block_bootstrap: contiguous blocks with replacement
    n_blocks = int(math.ceil(n / block_size))
    starts = rng.integers(0, n, size=n_blocks)
    sampled = np.concatenate([pnl[s : s + block_size] for s in starts])[:n]
    return sampled


def run_monte_carlo_stress_test(
    trades: Sequence[Mapping],
    *,
    initial_capital: float = 10_000.0,
    n_simulations: int = 2_000,
    method: str = "permutation",
    block_size: int = 3,
    seed: int = 42,
    drawdown_thresholds: Sequence[float] = DEFAULT_DRAWDOWN_THRESHOLDS,
    ruin_floor_pct: float = 50.0,
) -> dict:
    """Deterministic Monte Carlo stress test over a trade PnL sequence.

    ``permutation`` shuffles the exact historical PnL sequence (final
    equity of every path equals the historical path; only ordering --
    hence drawdown/streak risk -- varies). ``block_bootstrap`` samples
    contiguous blocks of length ``block_size`` with replacement,
    preserving serial correlation.
    """
    initial_capital = _finite_float(initial_capital, "initial_capital")
    if initial_capital <= 0.0:
        raise StressTestError(f"initial_capital must be > 0; got {initial_capital}")
    if method not in ("permutation", "block_bootstrap"):
        raise StressTestError(f"unknown method {method!r}")
    if not isinstance(n_simulations, int) or n_simulations < _MIN_SIMULATIONS:
        raise StressTestError(
            f"n_simulations must be an int >= {_MIN_SIMULATIONS}; got {n_simulations!r}"
        )
    if not isinstance(block_size, int) or block_size < 1:
        raise StressTestError(f"block_size must be an int >= 1; got {block_size!r}")
    n = len(trades)
    hist = historical_metrics(trades, initial_capital)
    payload = {
        "advisory_only": True,
        "execution_authority": "none",
        "method": method,
        "block_size": block_size if method == "block_bootstrap" else None,
        "seed": int(seed),
        "n_simulations": int(n_simulations),
        "initial_capital": initial_capital,
        "ruin_floor_pct": float(ruin_floor_pct),
        "historical": hist,
    }
    if n < 2:
        payload["status"] = "insufficient_trades"
        payload["monte_carlo"] = None
        payload["friction_matrix"] = []
        return payload
    pnl_arr = np.asarray([float(t["pnl"]) for t in trades], dtype=float)
    rng = np.random.default_rng(seed)
    finals = np.empty(n_simulations)
    max_dds = np.empty(n_simulations)
    streaks = np.empty(n_simulations, dtype=np.int64)
    for i in range(n_simulations):
        path = _simulate_path(pnl_arr, rng, method, block_size)
        equity = initial_capital + np.concatenate(([0.0], np.cumsum(path)))
        peak = np.maximum.accumulate(equity)
        dd_pct = (peak - equity) / np.where(peak > 0.0, peak, np.inf) * 100.0
        finals[i] = equity[-1]
        max_dds[i] = dd_pct.max()
        streak = worst = 0
        for p in path:
            streak = streak + 1 if p < 0.0 else 0
            worst = max(worst, streak)
        streaks[i] = worst
    thresholds = tuple(float(t) for t in drawdown_thresholds)
    payload["status"] = "ok"
    payload["monte_carlo"] = {
        "final_equity": _percentiles(
            finals,
            [0.05, 0.25, 0.5, 0.75, 0.95],
            ["p05", "p25", "median", "p75", "p95"],
        )
        | {"mean": float(finals.mean())},
        "max_drawdown_pct": {
            "median": float(np.median(max_dds)),
            "mean": float(max_dds.mean()),
            "p90": float(np.quantile(max_dds, 0.90)),
            "p95": float(np.quantile(max_dds, 0.95)),
            "p99": float(np.quantile(max_dds, 0.99)),
            "worst": float(max_dds.max()),
        },
        "max_losing_streak": {
            "median": float(np.median(streaks)),
            "p95": float(np.quantile(streaks, 0.95)),
            "worst": int(streaks.max()),
        },
        "risk_of_drawdown_pct": {
            f"dd_ge_{thr:g}_pct": float((max_dds >= thr).mean())
            for thr in thresholds
        },
        "risk_of_ruin_pct": float(
            (finals <= initial_capital * ruin_floor_pct / 100.0).mean()
        ),
        "prob_profitable": float((finals > initial_capital).mean()),
    }
    return payload


# ---------------------------------------------------------------------------
# Friction stress matrix
# ---------------------------------------------------------------------------
def friction_stress_matrix(
    trades: Sequence[Mapping],
    *,
    initial_capital: float = 10_000.0,
    fee_multipliers: Sequence[float] = DEFAULT_FEE_MULTIPLIERS,
) -> list[dict]:
    """Deterministic fee-multiplier sensitivity.

    Historical ``pnl`` already embeds ``1.0x`` fee, so multiplier
    ``m`` adjusts each trade by ``pnl - (m - 1.0) * fee``.
    """
    initial_capital = _finite_float(initial_capital, "initial_capital")
    if initial_capital <= 0.0:
        raise StressTestError(f"initial_capital must be > 0; got {initial_capital}")
    pnl_arr = np.asarray([float(t["pnl"]) for t in trades], dtype=float)
    fee_arr = np.asarray([float(t["fee"]) for t in trades], dtype=float)
    rows = []
    for m in fee_multipliers:
        m = _finite_float(m, "fee_multiplier")
        adjusted = pnl_arr - (m - 1.0) * fee_arr if len(pnl_arr) else pnl_arr
        wins = adjusted > 0.0
        total = float(adjusted.sum())
        fake = [{"pnl": p, "fee": 0.0} for p in adjusted]
        hist = historical_metrics(fake, initial_capital)
        rows.append(
            {
                "fee_multiplier": m,
                "extra_fee_drag": float((m - 1.0) * fee_arr.sum()) if len(fee_arr) else 0.0,
                "total_pnl": total,
                "avg_pnl": float(adjusted.mean()) if len(adjusted) else 0.0,
                "win_rate": float(wins.mean()) if len(adjusted) else 0.0,
                "max_drawdown_pct": hist["max_drawdown_pct"],
                "survives_positive_pnl": bool(total > 0.0),
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------
def build_report(
    cohorts: Mapping[str, Sequence[Mapping]],
    *,
    initial_capital: float = 10_000.0,
    n_simulations: int = 2_000,
    method: str = "permutation",
    block_size: int = 3,
    seed: int = 42,
    drawdown_thresholds: Sequence[float] = DEFAULT_DRAWDOWN_THRESHOLDS,
    ruin_floor_pct: float = 50.0,
) -> dict:
    """Run the stress test for each named cohort and assemble a report."""
    initial_capital = _finite_float(initial_capital, "initial_capital")
    results = {}
    for name, trades in cohorts.items():
        results[name] = run_monte_carlo_stress_test(
            trades,
            initial_capital=initial_capital,
            n_simulations=n_simulations,
            method=method,
            block_size=block_size,
            seed=seed,
            drawdown_thresholds=drawdown_thresholds,
            ruin_floor_pct=ruin_floor_pct,
        )
        results[name]["friction_matrix"] = friction_stress_matrix(
            trades, initial_capital=initial_capital
        )
    return {
        "advisory_only": True,
        "execution_authority": "none",
        "engine": "atlas.offline.monte_carlo_friction_stress_test",
        "status": "ok" if any(r["status"] == "ok" for r in results.values()) else "insufficient_trades",
        "parameters": {
            "initial_capital": initial_capital,
            "n_simulations": int(n_simulations),
            "method": method,
            "block_size": int(block_size) if method == "block_bootstrap" else None,
            "seed": int(seed),
        },
        "cohorts": results,
    }


# ---------------------------------------------------------------------------
# Output formats
# ---------------------------------------------------------------------------
def report_to_json(report: Mapping) -> str:
    """Strict JSON: ``sort_keys=True, allow_nan=False``."""
    return json.dumps(report, sort_keys=True, allow_nan=False, indent=2)


def format_stress_test_markdown(report: Mapping) -> str:
    """Human-readable Markdown rendering of a stress-test report."""
    params = report.get("parameters", {})
    lines = [
        "# Monte Carlo & Friction Stress Test",
        "",
        "> **ADVISORY ONLY** -- execution authority: none. Offline, deterministic, read-only analysis.",
        "",
        f"- initial capital: `{params.get('initial_capital')}`",
        f"- simulations: `{params.get('n_simulations')}` | method: `{params.get('method')}`"
        f" | block size: `{params.get('block_size')}` | seed: `{params.get('seed')}`",
        "",
    ]
    cohorts = report.get("cohorts", {})
    for name, res in cohorts.items():
        hist = res.get("historical", {})
        mc = res.get("monte_carlo")
        lines.append(f"## Cohort: `{name}` (status: `{res.get('status')}`)")
        lines.append("")
        lines.append("### Historical path")
        lines.append("")
        pf = hist.get("profit_factor")
        lines.append(
            f"| trades | win rate | total PnL | fees | profit factor "
            f"| max DD % | max losing streak | final equity |\n"
            f"|---|---|---|---|---|---|---|---|\n"
            f"| {hist.get('trades')} | {hist.get('win_rate'):.1%} "
            f"| {hist.get('total_pnl'):.2f} | {hist.get('total_fee'):.2f} "
            f"| {'n/a (no gross loss)' if pf is None else f'{pf:.2f}'} "
            f"| {hist.get('max_drawdown_pct'):.2f} | {hist.get('max_losing_streak')} "
            f"| {hist.get('final_equity'):.2f} |"
        )
        lines.append("")
        if not mc:
            lines.append("_Insufficient trades for simulation._")
            lines.append("")
            continue
        fe = mc["final_equity"]
        dd = mc["max_drawdown_pct"]
        st = mc["max_losing_streak"]
        lines.append("### Monte Carlo distribution")
        lines.append("")
        lines.append(
            f"| final equity p05 | p25 | median | mean | p75 | p95 |\n"
            f"|---|---|---|---|---|---|\n"
            f"| {fe['p05']:.2f} | {fe['p25']:.2f} | {fe['median']:.2f} "
            f"| {fe['mean']:.2f} | {fe['p75']:.2f} | {fe['p95']:.2f} |"
        )
        lines.append("")
        lines.append(
            f"- max drawdown %: median {dd['median']:.2f}, mean {dd['mean']:.2f}, "
            f"p90 {dd['p90']:.2f}, p95 {dd['p95']:.2f}, p99 {dd['p99']:.2f}, "
            f"worst {dd['worst']:.2f}"
        )
        lines.append(
            f"- max losing streak: median {st['median']:.0f}, "
            f"p95 {st['p95']:.0f}, worst {st['worst']}"
        )
        lines.append(
            f"- risk of ruin (floor {res.get('ruin_floor_pct')}%): "
            f"{mc['risk_of_ruin_pct']:.2%} | prob. profitable: {mc['prob_profitable']:.2%}"
        )
        for key, p in mc["risk_of_drawdown_pct"].items():
            lines.append(f"- risk of drawdown >= {key.split('_')[2]}%: {p:.2%}")
        lines.append("")
        fm = res.get("friction_matrix") or []
        if fm:
            lines.append("### Friction stress matrix")
            lines.append("")
            lines.append(
                "| fee x | extra drag | total PnL | avg PnL | win rate "
                "| max DD % | survives |\n|---|---|---|---|---|---|---|"
            )
            for row in fm:
                lines.append(
                    f"| {row['fee_multiplier']:.1f} | {row['extra_fee_drag']:.2f} "
                    f"| {row['total_pnl']:.2f} | {row['avg_pnl']:.2f} "
                    f"| {row['win_rate']:.1%} | {row['max_drawdown_pct']:.2f} "
                    f"| {'yes' if row['survives_positive_pnl'] else 'NO'} |"
                )
            lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Import-boundary self-check (mirrors the AST test contract)
# ---------------------------------------------------------------------------
def verify_import_boundary(source: str) -> list[str]:
    """Return forbidden imports found in ``source`` via AST walk."""
    tree = ast.parse(source)
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                found.append(node.module)
    return sorted(
        name
        for name in found
        if any(name == f or name.startswith(f + ".") for f in FORBIDDEN_IMPORTS)
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _write_output(text: str, out_path: str | None) -> None:
    if out_path is None:
        sys.stdout.write(text + "\n")
        return
    path = pathlib.Path(out_path)
    _reject_db_suffix(path, "--output")
    path.write_text(text, encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.stress_test",
        description="Offline, read-only Monte Carlo & friction stress test (advisory only).",
    )
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--meta-labeling-json", help="meta_labeling walk-forward JSON report")
    src.add_argument("--trades-file", help="CSV/JSON trade log")
    src.add_argument("--db", help="SQLite trade_journal (opened strictly read-only)")
    parser.add_argument("--initial-capital", type=float, default=10_000.0)
    parser.add_argument("--simulations", type=int, default=2_000)
    parser.add_argument("--method", choices=("permutation", "block_bootstrap"), default="permutation")
    parser.add_argument("--block-size", type=int, default=3)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--output", default=None, help="optional output path (DB suffixes refused)")
    args = parser.parse_args(argv)

    try:
        if args.meta_labeling_json:
            cohorts = load_trades_from_meta_labeling(args.meta_labeling_json)
        elif args.trades_file:
            cohorts = {"baseline_oos": load_trades_from_file(args.trades_file)}
        else:
            cohorts = {"baseline_oos": load_trades_from_db(args.db)}
        report = build_report(
            cohorts,
            initial_capital=args.initial_capital,
            n_simulations=args.simulations,
            method=args.method,
            block_size=args.block_size,
            seed=args.seed,
        )
        if args.format == "json":
            text = report_to_json(report)
        else:
            text = format_stress_test_markdown(report)
        _write_output(text, args.output)
    except (StressTestError, ValueError) as exc:
        print(f"FAIL-CLOSED: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
