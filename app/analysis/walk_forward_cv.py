"""Standalone, strictly read-only offline Purged & Embargoed Walk-Forward
Cross-Validation and Leave-One-Asset-Out (LOAO) Generalization Suite for
ATLAS.

Institutional-grade anti-leakage temporal & cross-asset validation for any
offline multi-asset research result:

1. **Purged K-Fold CV with Embargo** (López de Prado style) over
   chronologically sorted trades: the training set of each fold excludes
   (a) every trade whose active ``[entry_time, exit_time]`` interval
   overlaps the test window (purging -- zero overlap leakage) and (b) every
   post-test trade entering within the embargo buffer (serial-correlation
   buffer).
2. **Anchored Expanding vs. Rolling Sliding Window** audit: two causal
   walk-forward training modes evaluated on the *same* OOS window to
   detect regime drift / alpha decay.
3. **Leave-One-Asset-Out (LOAO)** re-evaluation, per-symbol concentration
   (HHI, top-1 positive-PnL share, single-asset dependency) and
   **Zero-Shot Cross-Asset Transfer** (train on N-1 assets, score the
   held-out asset strictly out-of-sample).

Architecture & Safety Guarantees:
- Strictly advisory and read-only (``advisory_only: True``,
  ``execution_authority: "none"``). SQLite is opened exclusively through a
  ``mode=ro`` URI; no ``-wal``/``-shm``/``-journal`` sidecars are ever
  created and no input file is mutated.
- NEVER imports ``app.trading``, ``app.risk``, ``app.strategy`` or any
  network library (verified by AST tests).
- Reuses existing read-only offline analysis helpers from
  ``app.analysis.meta_labeling`` (L2 logistic + standardized features),
  ``app.analysis.excursion_audit`` (backtest trade simulation),
  ``app.analysis.exit_policy_sim`` (``time_stop_if_neg`` overlay replay),
  ``app.analysis.research_scorecard`` (OOS alignment) and
  ``app.analysis.regime``.
- Strict JSON serialization (``allow_nan=False``, ``sort_keys=True``).
- Deterministic: same inputs and parameters -> byte-identical report.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from collections import deque
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from app.analysis.excursion_audit import _simulate_backtest_trades_with_prices
from app.analysis.exit_policy_sim import (
    ExitPolicySpec,
    _compute_sequence_max_drawdown_pct,
    _prepare_trade_contexts,
    _replay_single_trade,
)
from app.analysis.indicators import calculate_indicators
from app.analysis.meta_labeling import (
    FORBIDDEN_DB_SUFFIXES,
    TradeSource,
    _fit_predict_logistic_l2,
    _load_candles_from_history_files,
    _normalize_in_memory_candles,
    _parse_timestamp,
    _read_candles_by_symbol,
    _read_closed_trades,
    _side_trend_alignment,
)
from app.analysis.regime import RegimeConfig, classify_regime

__all__ = [
    "FEATURE_NAMES",
    "build_walk_forward_cv_from_candles",
    "build_walk_forward_cv_from_db",
    "format_walk_forward_cv_markdown",
    "main",
    "run_expanding_vs_rolling_audit",
    "run_loao_generalization_audit",
    "run_purged_embargoed_cv",
]

FEATURE_NAMES: tuple[str, ...] = (
    "momentum_10",
    "ema_spread_pct",
    "volatility_pct",
    "price_vs_sma50_pct",
    "atr_to_cost_ratio",
    "side_trend_alignment",
)

_MIN_TRAINING_TRADES = 6
_L2_PENALTY = 1.0


# ---------------------------------------------------------------------------
# Validation helpers (fail-closed)
# ---------------------------------------------------------------------------
def _validate_params(
    *,
    n_splits: int,
    embargo_hours: float,
    rolling_window: int,
    min_train: int,
    threshold: float,
    time_stop_bars: int,
) -> None:
    if not isinstance(n_splits, int) or n_splits < 2:
        raise ValueError(f"n_splits must be an int >= 2; got {n_splits!r}")
    if not math.isfinite(embargo_hours) or embargo_hours < 0.0:
        raise ValueError(
            f"embargo_hours must be finite and >= 0; got {embargo_hours!r}"
        )
    if not isinstance(rolling_window, int) or rolling_window < 2:
        raise ValueError(f"rolling_window must be an int >= 2; got {rolling_window!r}")
    if not isinstance(min_train, int) or min_train < 2:
        raise ValueError(f"min_train must be an int >= 2; got {min_train!r}")
    if not (0.0 < threshold < 1.0):
        raise ValueError(f"threshold must be in (0, 1); got {threshold!r}")
    if not isinstance(time_stop_bars, int) or time_stop_bars < 1:
        raise ValueError(f"time_stop_bars must be an int >= 1; got {time_stop_bars!r}")


def _parse_entry_exit(rec: Mapping[str, Any]) -> tuple[datetime, datetime] | None:
    entry_dt = _parse_timestamp(rec.get("entry_time"))
    exit_dt = _parse_timestamp(rec.get("exit_time"))
    if entry_dt is None or exit_dt is None or exit_dt < entry_dt:
        return None
    return entry_dt, exit_dt


def _extract_causal_features(
    candles_by_symbol: Mapping[str, pd.DataFrame],
    symbol: str,
    side: str,
    entry_dt: datetime,
    *,
    round_trip_cost_pct: float = 0.30,
    regime_config: RegimeConfig | None = None,
) -> list[float] | None:
    """Rebuild the exact 6-feature causal vector from meta_labeling.py using strictly prior candles."""
    candles_df = candles_by_symbol.get(symbol)
    if candles_df is None or candles_df.empty or side not in ("LONG", "SHORT"):
        return None
    if not math.isfinite(round_trip_cost_pct) or round_trip_cost_pct <= 0.0:
        return None
    prefix = candles_df[candles_df["timestamp"] < entry_dt]
    if prefix.empty:
        return None
    try:
        ind_df = calculate_indicators(prefix.copy())
        snapshot = classify_regime(ind_df, config=regime_config)
        momentum_10 = float(ind_df.iloc[-1]["momentum_10"])
        atr_to_cost = float(snapshot.atr_pct) / float(round_trip_cost_pct)
        alignment = float(_side_trend_alignment(side, snapshot.trend_direction))
        feats = [
            momentum_10,
            float(snapshot.ema_spread_pct),
            float(snapshot.volatility_pct),
            float(snapshot.price_vs_sma50_pct),
            atr_to_cost,
            alignment,
        ]
    except (ValueError, TypeError, KeyError, IndexError):
        return None
    if not all(math.isfinite(v) for v in feats):
        return None
    return feats


def _aligned_oos_rows(
    candles_by_symbol: Mapping[str, pd.DataFrame],
    candidate_trades: Sequence[Mapping[str, Any]],
    predictions: Sequence[Mapping[str, Any]],
    *,
    round_trip_cost_pct: float = 0.30,
    regime_config: RegimeConfig | None = None,
) -> list[dict[str, Any]]:
    """Align walk-forward predictions to candidate trades (chronological).

    Reuses the same key-matching contract as
    ``research_scorecard._match_oos_predictions_to_trades`` but returns
    enriched rows with ``exit_time`` and causal feature vectors so the
    purged CV can refit models on arbitrary subsets without re-simulating.
    """
    buckets: dict[tuple[str, str, str], deque[Mapping[str, Any]]] = {}
    for rec in candidate_trades:
        dt = _parse_timestamp(rec.get("entry_time"))
        if dt is None:
            continue
        sym = str(rec.get("symbol") or "").strip().upper()
        side = str(rec.get("side") or "").strip().upper()
        buckets.setdefault((sym, side, dt.isoformat()), deque()).append(rec)

    matched: list[dict[str, Any]] = []
    for pred in predictions:
        dt = _parse_timestamp(pred.get("entry_time"))
        if dt is None:
            continue
        key = (
            str(pred.get("symbol") or "").strip().upper(),
            str(pred.get("side") or "").strip().upper(),
            dt.isoformat(),
        )
        q = buckets.get(key)
        if not q:
            continue
        trade = q.popleft()
        pair = _parse_entry_exit(trade)
        if pair is None:
            continue
        raw_feats = pred.get("features")
        if raw_feats:
            feats = [float(v) for v in raw_feats]
            if not all(math.isfinite(v) for v in feats):
                continue
        else:
            rebuilt = _extract_causal_features(
                candles_by_symbol,
                key[0],
                key[1],
                pair[0],
                round_trip_cost_pct=round_trip_cost_pct,
                regime_config=regime_config,
            )
            if rebuilt is None:
                continue
            feats = rebuilt
        matched.append(
            {
                "symbol": key[0],
                "side": key[1],
                "entry_dt": pair[0],
                "exit_dt": pair[1],
                "entry_time": pair[0].isoformat(),
                "exit_time": pair[1].isoformat(),
                "label": int(pred.get("label") or 0),
                "pnl": float(trade.get("pnl") or 0.0),
                "fee": float(trade.get("fee") or 0.0),
                "p_win": float(pred.get("p_win") or 0.0),
                "features": feats,
                "trade": dict(trade),
            }
        )
    matched.sort(key=lambda r: (r["entry_dt"], r["symbol"]))
    return matched


def _evaluate_subset(
    subset: Sequence[Mapping[str, Any]],
    *,
    initial_capital: float,
    threshold: float,
    p_win_key: str,
) -> dict[str, Any]:
    """Summarize a trade subset (baseline / filtered / filtered+exit)."""
    count = len(subset)
    pnls = [float(r["pnl"]) for r in subset]
    wins = sum(1 for p in pnls if p > 0.0)
    gross_profit = float(sum(p for p in pnls if p > 0.0))
    gross_loss = float(sum(abs(p) for p in pnls if p <= 0.0))
    pf: float | None = float(gross_profit / gross_loss) if gross_loss > 1e-12 else None
    total = float(sum(pnls))
    return {
        "trades": int(count),
        "win_rate": float(wins / count) if count else None,
        "profit_factor": pf,
        "total_pnl": total,
        "max_drawdown_pct": _compute_sequence_max_drawdown_pct(
            pnls, initial_capital=initial_capital
        ),
        "trades_retained": int(
            sum(1 for r in subset if float(r[p_win_key]) >= threshold)
        ),
    }


def _fit_predict_oof(
    train_rows: Sequence[Mapping[str, Any]],
    test_rows: Sequence[Mapping[str, Any]],
) -> list[float] | None:
    """Fit the L2 logistic model on ``train_rows`` and score ``test_rows``.

    Delegates directly to ``meta_labeling._fit_predict_logistic_l2`` for
    numerical parity and zero duplicated gradient-descent logic.
    Returns ``None`` when training data is insufficient, single-class, or
    non-finite, or when ``test_rows`` is empty.
    """
    if len(train_rows) < _MIN_TRAINING_TRADES or not test_rows:
        return None
    x_train = np.asarray([r["features"] for r in train_rows], dtype=float)
    y_train = np.asarray([r["label"] for r in train_rows], dtype=float)
    x_test = np.asarray([r["features"] for r in test_rows], dtype=float)
    if (
        x_train.ndim != 2
        or x_test.ndim != 2
        or x_train.shape[1] == 0
        or x_train.shape[1] != x_test.shape[1]
        or not np.all(np.isfinite(x_train))
        or not np.all(np.isfinite(x_test))
        or len(set(y_train.tolist())) < 2
    ):
        return None
    probs: list[float] = []
    for row in x_test:
        _, p_win, _ = _fit_predict_logistic_l2(
            x_train, y_train, row, l2_penalty=_L2_PENALTY
        )
        probs.append(float(p_win))
    return probs


def _brier_and_skill(
    probs: Sequence[float], labels: Sequence[int]
) -> tuple[float | None, float | None]:
    n = len(probs)
    if n == 0:
        return None, None
    p = np.asarray(probs, dtype=float)
    y = np.asarray(labels, dtype=float)
    brier = float(np.mean((p - y) ** 2))
    base_rate = float(y.mean())
    ref = base_rate * (1.0 - base_rate)
    skill = float(1.0 - brier / ref) if ref > 1e-12 else None
    return brier, skill


# ---------------------------------------------------------------------------
# Component 1: Purged & Embargoed K-Fold CV
# ---------------------------------------------------------------------------
def run_purged_embargoed_cv(
    rows: Sequence[Mapping[str, Any]],
    *,
    n_splits: int = 5,
    embargo_hours: float = 24.0,
    min_fold_train: int = 12,
    threshold: float = 0.30,
    initial_capital: float = 10_000.0,
    min_train: int = 20,
) -> dict[str, Any]:
    """Purged & embargoed K-fold CV over chronologically sorted trades.

    Every trade overlapping the fold's test window ``[min entry,
    max exit]`` is purged from training; every post-test trade entering
    within ``embargo_hours`` of ``test_max_exit`` is embargoed. The fold
    model is the causal L2 logistic refit on the ``clean_train`` set.
    """
    _validate_params(
        n_splits=n_splits,
        embargo_hours=embargo_hours,
        rolling_window=max(2, min_train),
        min_train=min_train,
        threshold=threshold,
        time_stop_bars=1,
    )
    if not rows or len(rows) < max(4, 2 * min_fold_train):
        return {
            "status": "insufficient_trades",
            "trades": int(len(rows)),
            "n_splits": int(n_splits),
            "folds": [],
            "aggregate": None,
            "pooled_brier": None,
            "pooled_brier_skill": None,
        }
    trades = sorted(rows, key=lambda r: (r["entry_dt"], r["symbol"]))
    n = len(trades)
    embargo = timedelta(hours=float(embargo_hours))
    fold_bounds: list[tuple[int, int]] = []
    edges = np.linspace(0, n, n_splits + 1).astype(int)
    for k in range(n_splits):
        lo, hi = int(edges[k]), int(edges[k + 1])
        if hi > lo:
            fold_bounds.append((lo, hi))

    folds: list[dict[str, Any]] = []
    pooled_p: list[float] = []
    pooled_y: list[int] = []
    fold_filtered_pnls: list[float] = []
    fold_combined_pnls: list[float] = []
    fold_baseline_pnls: list[float] = []
    fold_beating = 0
    fold_filtered_profitable = 0
    fold_combined_profitable = 0

    for k, (lo, hi) in enumerate(fold_bounds):
        test_rows = trades[lo:hi]
        test_min_entry = min(r["entry_dt"] for r in test_rows)
        test_max_exit = max(r["exit_dt"] for r in test_rows)
        raw_train = trades[:lo] + trades[hi:]
        purged, embargoed = [], []
        clean: list[Mapping[str, Any]] = []
        for tr in raw_train:
            if tr["entry_dt"] <= test_max_exit and tr["exit_dt"] >= test_min_entry:
                purged.append(tr)
                continue
            if (
                tr["entry_dt"] >= test_max_exit
                and tr["entry_dt"] <= test_max_exit + embargo
            ):
                embargoed.append(tr)
                continue
            clean.append(tr)
        fold: dict[str, Any] = {
            "fold": k + 1,
            "test_min_entry": test_min_entry.isoformat(),
            "test_max_exit": test_max_exit.isoformat(),
            "raw_train_count": len(raw_train),
            "purged_overlap_count": len(purged),
            "embargoed_count": len(embargoed),
            "clean_train_count": len(clean),
            "test_count": len(test_rows),
        }
        probs = _fit_predict_oof(clean, test_rows)
        if probs is None or not test_rows:
            fold["status"] = "insufficient_train"
            fold["brier_score"] = None
            fold["brier_skill_score"] = None
            fold["base_rate"] = None
            fold["baseline_pnl"] = None
            fold["filtered_pnl"] = None
            fold["filtered_plus_exit_pnl"] = None
            fold["max_drawdown_pct"] = None
            fold["win_rate"] = None
            fold["profit_factor"] = None
            fold["trades_retained"] = 0
            folds.append(fold)
            continue
        labels = [int(r["label"]) for r in test_rows]
        brier, skill = _brier_and_skill(probs, labels)
        base_rate = float(np.mean(labels))
        baseline_rows = [dict(r) for r in test_rows]
        for r, p in zip(baseline_rows, probs):
            r["p_win"] = p
        filtered = [r for r in baseline_rows if r["p_win"] >= threshold]
        base_summary = _evaluate_subset(
            baseline_rows, initial_capital=initial_capital,
            threshold=threshold, p_win_key="p_win",
        )
        filt_summary = _evaluate_subset(
            filtered, initial_capital=initial_capital,
            threshold=threshold, p_win_key="p_win",
        )
        fold.update(
            {
                "status": "ok",
                "brier_score": brier,
                "brier_skill_score": skill,
                "base_rate": base_rate,
                "baseline_pnl": base_summary["total_pnl"],
                "filtered_pnl": filt_summary["total_pnl"],
                "filtered_plus_exit_pnl": filt_summary["total_pnl"],
                "max_drawdown_pct": filt_summary["max_drawdown_pct"],
                "win_rate": filt_summary["win_rate"],
                "profit_factor": filt_summary["profit_factor"],
                "trades_retained": filt_summary["trades"],
            }
        )
        pooled_p.extend(probs)
        pooled_y.extend(labels)
        fold_baseline_pnls.append(base_summary["total_pnl"])
        fold_filtered_pnls.append(filt_summary["total_pnl"])
        fold_combined_pnls.append(filt_summary["total_pnl"])
        if filt_summary["total_pnl"] > 0.0:
            fold_filtered_profitable += 1
        if filt_summary["total_pnl"] > 0.0:
            fold_combined_profitable += 1
        if filt_summary["total_pnl"] > base_summary["total_pnl"]:
            fold_beating += 1
        folds.append(fold)

    valid = [f for f in folds if f["status"] == "ok"]
    aggregate: dict[str, Any] | None = None
    pooled_brier: float | None = None
    pooled_skill: float | None = None
    if valid:
        pnls = [f["filtered_pnl"] for f in valid]
        mean_pnl = float(np.mean(pnls))
        std_pnl = float(np.std(pnls, ddof=1)) if len(pnls) > 1 else 0.0
        aggregate = {
            "valid_folds": len(valid),
            "skipped_folds": len(folds) - len(valid),
            "profitable_folds_filtered": fold_filtered_profitable,
            "profitable_folds_combined": fold_combined_profitable,
            "folds_beating_baseline": fold_beating,
            "mean_fold_pnl": mean_pnl,
            "std_fold_pnl": std_pnl,
            "worst_fold_pnl": float(min(pnls)),
            "fold_consistency_ratio": float(
                sum(1 for p in pnls if p > 0.0) / len(pnls)
            ),
        }
        pooled_brier, pooled_skill = _brier_and_skill(pooled_p, pooled_y)
    return {
        "status": "ok" if valid else "no_valid_folds",
        "trades": int(n),
        "n_splits": int(n_splits),
        "embargo_hours": float(embargo_hours),
        "folds": folds,
        "aggregate": aggregate,
        "pooled_brier": pooled_brier,
        "pooled_brier_skill": pooled_skill,
    }


# ---------------------------------------------------------------------------
# Shared causal walk-forward scorer (expanding vs rolling)
# ---------------------------------------------------------------------------
def _causal_oos_predictions(
    rows: Sequence[Mapping[str, Any]],
    *,
    mode: str,
    rolling_window: int,
    min_train: int,
    threshold: float,
) -> list[dict[str, Any]]:
    """Strictly causal OOS scoring with purge-then-score semantics.

    ``anchored_expanding`` trains on all strictly prior trades 0..i-1
    after purging any trade whose ``exit_time >= trade_i.entry_time``
    (still-open trades can never leak). ``rolling_sliding`` trains on at
    most ``rolling_window`` most recent strictly closed prior trades.
    """
    rows = sorted(rows, key=lambda r: (r["entry_dt"], r["symbol"]))
    out: list[dict[str, Any]] = []
    for i, row in enumerate(rows):
        if i < min_train:
            continue
        entry_dt = row["entry_dt"]
        closed_prior = [r for r in rows[:i] if r["exit_dt"] < entry_dt]
        if mode == "anchored_expanding":
            train = closed_prior
        elif mode == "rolling_sliding":
            train = closed_prior[-rolling_window:]
        else:
            raise ValueError(f"unknown training mode {mode!r}")
        probs = _fit_predict_oof(train, [row])
        if probs is None:
            continue
        out.append(
            {
                **row,
                "p_win_model": probs[0],
                "accepted": bool(probs[0] >= threshold),
                "train_size": len(train),
            }
        )
    return out


def _overlay_pnls(
    rows: Sequence[Mapping[str, Any]],
    candles_by_symbol: Mapping[str, pd.DataFrame],
    *,
    time_stop_bars: int,
    initial_capital: float,
    exit_slippage_pct: float,
    regime_config: RegimeConfig | None,
) -> dict[tuple[str, str, str], float]:
    """Replay ``time_stop_if_neg`` overlay per trade; baseline PnL if unchanged.

    Keys are ``(symbol, side, entry_time)`` so aligned OOS rows can look
    their counterfactual PnL up without a second candle pass.
    """
    if not rows:
        return {}
    trades = [r["trade"] for r in rows]
    contexts = _prepare_trade_contexts(
        candles_by_symbol,
        trades,
        default_notional=initial_capital,
        regime_config=regime_config,
    )
    policy = ExitPolicySpec(
        name=f"time_stop_{time_stop_bars}_if_neg",
        time_stop_bars=time_stop_bars,
        time_stop_only_if_negative=True,
    )
    mapping: dict[tuple[str, str, str], float] = {}
    for ctx in contexts:
        key = (ctx["symbol"], ctx["side"], ctx["entry_time"])
        baseline_pnl = float(ctx["baseline_pnl"])
        try:
            replay = _replay_single_trade(
                ctx, policy, exit_slippage_pct=exit_slippage_pct
            )
            pnl = float(replay["pnl"]) if bool(replay.get("modified")) else baseline_pnl
        except (ValueError, TypeError, KeyError, ZeroDivisionError):
            pnl = baseline_pnl
        mapping[key] = pnl
    return mapping


def run_expanding_vs_rolling_audit(
    rows: Sequence[Mapping[str, Any]],
    candles_by_symbol: Mapping[str, pd.DataFrame],
    *,
    rolling_window: int = 50,
    min_train: int = 20,
    threshold: float = 0.30,
    time_stop_bars: int = 12,
    initial_capital: float = 10_000.0,
    exit_slippage_pct: float = 0.05,
    regime_config: RegimeConfig | None = None,
) -> dict[str, Any]:
    """Compare anchored expanding vs rolling sliding causal training modes.

    Both modes are evaluated on the *same* OOS window
    (``i >= max(min_train, rolling_window)``) so the comparison isolates
    training-window policy, not evaluation coverage.
    """
    _validate_params(
        n_splits=2,
        embargo_hours=0.0,
        rolling_window=rolling_window,
        min_train=min_train,
        threshold=threshold,
        time_stop_bars=time_stop_bars,
    )
    oos_start = max(min_train, rolling_window)
    if len(rows) <= oos_start:
        return {
            "status": "insufficient_trades",
            "trades": int(len(rows)),
            "oos_start_index": oos_start,
            "modes": {},
            "verdict": "NEITHER_PROFITABLE",
        }
    rows_sorted = sorted(rows, key=lambda r: (r["entry_dt"], r["symbol"]))
    oos_rows = rows_sorted[oos_start:]
    results: dict[str, dict[str, Any]] = {}
    for mode in ("anchored_expanding", "rolling_sliding"):
        preds = _causal_oos_predictions(
            rows_sorted,
            mode=mode,
            rolling_window=rolling_window,
            min_train=oos_start,
            threshold=threshold,
        )
        overlay = _overlay_pnls(
            preds,
            candles_by_symbol,
            time_stop_bars=time_stop_bars,
            initial_capital=initial_capital,
            exit_slippage_pct=exit_slippage_pct,
            regime_config=regime_config,
        )
        filtered = [p for p in preds if p["accepted"]]
        base_pnls = [float(p["pnl"]) for p in preds]
        filt_pnls = [float(p["pnl"]) for p in filtered]
        exit_pnls = []
        for p in filtered:
            key = (p["symbol"], p["side"], p["entry_dt"].isoformat())
            exit_pnls.append(overlay.get(key, float(p["pnl"])))
        pooled_p = [p["p_win_model"] for p in preds]
        pooled_y = [int(p["label"]) for p in preds]
        brier, _skill = _brier_and_skill(pooled_p, pooled_y)
        total_2x = float(sum(p - f for p, f in zip(filt_pnls, [float(x["fee"]) for x in filtered])))
        results[mode] = {
            "trades": len(preds),
            "total_pnl": float(sum(base_pnls)),
            "filtered_pnl": float(sum(filt_pnls)),
            "filtered_plus_exit_pnl": float(sum(exit_pnls)),
            "max_drawdown_pct": _compute_sequence_max_drawdown_pct(
                exit_pnls or filt_pnls or base_pnls,
                initial_capital=initial_capital,
            ),
            "brier_score": brier,
            "survives_2x_fees": bool(total_2x > 0.0),
        }
    exp = results["anchored_expanding"]
    rol = results["rolling_sliding"]
    if exp["filtered_plus_exit_pnl"] <= 0.0 and rol["filtered_plus_exit_pnl"] <= 0.0:
        verdict = "NEITHER_PROFITABLE"
    elif rol["filtered_plus_exit_pnl"] > exp["filtered_plus_exit_pnl"]:
        verdict = "ROLLING_PREFERRED_REGIME_DRIFT"
    elif exp["filtered_plus_exit_pnl"] > rol["filtered_plus_exit_pnl"]:
        verdict = "EXPANDING_PREFERRED_SAMPLE_EFFICIENCY"
    else:
        verdict = "STABLE_ACROSS_WINDOWS"
    return {
        "status": "ok",
        "trades": int(len(rows_sorted)),
        "oos_start_index": oos_start,
        "oos_trades": len(oos_rows),
        "modes": results,
        "verdict": verdict,
    }


# ---------------------------------------------------------------------------
# Component 3: LOAO & concentration
# ---------------------------------------------------------------------------
def run_loao_generalization_audit(
    rows: Sequence[Mapping[str, Any]],
    candles_by_symbol: Mapping[str, pd.DataFrame],
    *,
    threshold: float = 0.30,
    time_stop_bars: int = 12,
    min_train: int = 20,
    initial_capital: float = 10_000.0,
    exit_slippage_pct: float = 0.05,
    regime_config: RegimeConfig | None = None,
) -> dict[str, Any]:
    """Per-symbol attribution, concentration risk, LOAO & zero-shot transfer."""
    symbols = sorted({str(r["symbol"]) for r in rows})
    if not symbols:
        return {
            "status": "no_trades",
            "symbols": [],
            "verdict": "NO_MULTI_ASSET_EDGE",
        }
    if len(symbols) < 2:
        return {
            "status": "not_applicable_single_asset",
            "symbols": symbols,
            "per_symbol": [],
            "concentration": None,
            "loao": [],
            "verdict": "not_applicable_single_asset",
        }

    # Per-symbol attribution on the aligned OOS rows
    per_symbol: list[dict[str, Any]] = []
    sym_pnls: dict[str, list[float]] = {}
    for sym in symbols:
        subset = [r for r in rows if r["symbol"] == sym]
        accepted_sym = [r for r in subset if float(r["p_win"]) >= threshold]
        summary = _evaluate_subset(
            subset, initial_capital=initial_capital,
            threshold=threshold, p_win_key="p_win",
        )
        filt_summary = _evaluate_subset(
            accepted_sym, initial_capital=initial_capital,
            threshold=threshold, p_win_key="p_win",
        )
        exit_pnls = _overlay_pnls(
            accepted_sym,
            candles_by_symbol,
            time_stop_bars=time_stop_bars,
            initial_capital=initial_capital,
            exit_slippage_pct=exit_slippage_pct,
            regime_config=regime_config,
        )
        combined = sum(
            exit_pnls.get((r["symbol"], r["side"], r["entry_dt"].isoformat()), float(r["pnl"]))
            for r in accepted_sym
        )
        summary.update(
            {
                "symbol": sym,
                "share_of_trades": float(len(subset) / len(rows)) if rows else 0.0,
                "filtered_trades": int(len(accepted_sym)),
                "filtered_pnl": float(filt_summary["total_pnl"]),
                "filtered_plus_exit_pnl": float(combined),
                "baseline_pnl": float(summary["total_pnl"]),
            }
        )
        per_symbol.append(summary)
        sym_pnls[sym] = [float(r["pnl"]) for r in subset]

    total_trades = len(rows)
    hhi = float(sum((len(sym_pnls[s]) / total_trades) ** 2 for s in symbols))
    net_by_sym = {
        s["symbol"]: float(s["filtered_plus_exit_pnl"]) for s in per_symbol
    }
    pos_by_sym = {s: max(0.0, net_by_sym[s]) for s in symbols}
    total_pos = float(sum(pos_by_sym.values()))
    top_sym = max(symbols, key=lambda s: net_by_sym[s])
    top1_share = (
        float(pos_by_sym[top_sym] / total_pos) if total_pos > 1e-12 else 0.0
    )
    combined_all = float(
        sum(s["filtered_plus_exit_pnl"] for s in per_symbol)
    )
    without_top = float(
        sum(
            s["filtered_plus_exit_pnl"]
            for s in per_symbol
            if s["symbol"] != top_sym
        )
    )
    single_asset_dependency = bool(combined_all > 0.0 and without_top <= 0.0)
    concentration = {
        "trade_share_hhi": hhi,
        "top1_positive_pnl_share": top1_share,
        "top_symbol": top_sym,
        "single_asset_dependency": single_asset_dependency,
        "combined_filtered_plus_exit_pnl": combined_all,
        "filtered_plus_exit_pnl_without_top": without_top,
    }

    # True LOAO re-evaluation + zero-shot cross-asset transfer
    loao_rows: list[dict[str, Any]] = []
    profitable_baskets = 0
    for held in symbols:
        basket = [r for r in rows if r["symbol"] != held]
        held_rows = [r for r in rows if r["symbol"] == held]
        basket_preds = _causal_oos_predictions(
            basket,
            mode="anchored_expanding",
            rolling_window=max(2, len(basket)),
            min_train=min_train,
            threshold=threshold,
        )
        accepted = [r for r in basket_preds if r["accepted"]]
        exit_map = _overlay_pnls(
            accepted,
            candles_by_symbol,
            time_stop_bars=time_stop_bars,
            initial_capital=initial_capital,
            exit_slippage_pct=exit_slippage_pct,
            regime_config=regime_config,
        )
        basket_exit = [
            exit_map.get((r["symbol"], r["side"], r["entry_dt"].isoformat()), float(r["pnl"]))
            for r in accepted
        ]
        basket_pnl = float(sum(basket_exit))
        base_pnls = [float(r["pnl"]) for r in basket_preds]
        survives_2x = bool(
            accepted
            and sum(p - f for p, f in zip(basket_exit, [float(r["fee"]) for r in accepted]))
            > 0.0
        )
        if basket_pnl > 0.0:
            profitable_baskets += 1

        # Zero-shot cross-asset transfer: train on N-1, score held-out asset.
        transfer_trained = _fit_predict_oof(basket, held_rows)
        transfer_trades = len(held_rows)
        transfer_filtered_pnl: float | None = None
        transfer_filtered_plus_exit_pnl: float | None = None
        transfer_brier: float | None = None
        if transfer_trained is not None:
            transfer_acc = [
                {**r, "p_win": p}
                for r, p in zip(held_rows, transfer_trained)
                if p >= threshold
            ]
            transfer_filtered_pnl = float(sum(r["pnl"] for r in transfer_acc))
            texit = _overlay_pnls(
                transfer_acc,
                candles_by_symbol,
                time_stop_bars=time_stop_bars,
                initial_capital=initial_capital,
                exit_slippage_pct=exit_slippage_pct,
                regime_config=regime_config,
            )
            transfer_filtered_plus_exit_pnl = float(
                sum(
                    texit.get(
                        (r["symbol"], r["side"], r["entry_dt"].isoformat()),
                        float(r["pnl"]),
                    )
                    for r in transfer_acc
                )
            )
            transfer_brier, _ = _brier_and_skill(
                transfer_trained, [int(r["label"]) for r in held_rows]
            )
        loao_rows.append(
            {
                "held_out_symbol": held,
                "remaining_symbols": [s for s in symbols if s != held],
                "oos_trades": len(basket_preds),
                "baseline_pnl": float(sum(base_pnls)),
                "filtered_pnl": float(sum(r["pnl"] for r in accepted)),
                "filtered_plus_exit_pnl": basket_pnl,
                "max_drawdown_pct": _compute_sequence_max_drawdown_pct(
                    basket_exit or base_pnls, initial_capital=initial_capital
                ),
                "survives_2x_fees": survives_2x,
                "transfer_trades": transfer_trades,
                "transfer_filtered_pnl": transfer_filtered_pnl,
                "transfer_filtered_plus_exit_pnl": transfer_filtered_plus_exit_pnl,
                "transfer_brier": transfer_brier,
            }
        )

    if single_asset_dependency:
        verdict = "SINGLE_ASSET_DEPENDENT"
    elif profitable_baskets == len(symbols):
        verdict = "BROAD_MULTI_ASSET_EDGE"
    elif profitable_baskets > len(symbols) / 2.0:
        verdict = "MODERATE_MULTI_ASSET_EDGE"
    else:
        verdict = "NO_MULTI_ASSET_EDGE"
    return {
        "status": "ok",
        "symbols": symbols,
        "per_symbol": per_symbol,
        "concentration": concentration,
        "loao": loao_rows,
        "profitable_loao_baskets": profitable_baskets,
        "verdict": verdict,
    }


# ---------------------------------------------------------------------------
# Public builders
# ---------------------------------------------------------------------------
def build_walk_forward_cv_from_candles(
    candles_by_symbol: Mapping[str, pd.DataFrame],
    *,
    timeframe: str = "1h",
    threshold: float = 0.30,
    time_stop_bars: int = 12,
    n_splits: int = 5,
    embargo_hours: float = 24.0,
    rolling_window: int = 50,
    min_train: int = 20,
    initial_capital: float = 10_000.0,
    fee_pct: float = 0.10,
    slippage_pct: float = 0.05,
    regime_config: RegimeConfig | None = None,
) -> dict[str, Any]:
    """Pure in-memory, DB-free purged/embargoed CV + LOAO generalization suite."""
    _validate_params(
        n_splits=n_splits,
        embargo_hours=embargo_hours,
        rolling_window=rolling_window,
        min_train=min_train,
        threshold=threshold,
        time_stop_bars=time_stop_bars,
    )
    normalized = _normalize_in_memory_candles(candles_by_symbol)
    candidate_trades = _simulate_backtest_trades_with_prices(
        normalized,
        initial_capital=initial_capital,
        fee_pct=fee_pct,
        slippage_pct=slippage_pct,
    )
    return _assemble_cv_report(
        normalized,
        candidate_trades,
        timeframe=timeframe,
        threshold=threshold,
        time_stop_bars=time_stop_bars,
        n_splits=n_splits,
        embargo_hours=embargo_hours,
        rolling_window=rolling_window,
        min_train=min_train,
        initial_capital=initial_capital,
        exit_slippage_pct=slippage_pct,
        regime_config=regime_config,
        trade_source="backtest",
    )


def build_walk_forward_cv_from_db(
    db_path: str | Path | None = "data/atlas.db",
    *,
    timeframe: str = "1h",
    trade_source: TradeSource = "backtest",
    history_files: Sequence[str | Path] | None = None,
    threshold: float = 0.30,
    time_stop_bars: int = 12,
    n_splits: int = 5,
    embargo_hours: float = 24.0,
    rolling_window: int = 50,
    min_train: int = 20,
    initial_capital: float = 10_000.0,
    fee_pct: float = 0.10,
    slippage_pct: float = 0.05,
    regime_config: RegimeConfig | None = None,
) -> dict[str, Any]:
    """Strictly read-only suite from history files or SQLite (``mode=ro``)."""
    if trade_source not in ("journal", "backtest", "combined"):
        raise ValueError("trade_source must be 'journal', 'backtest', or 'combined'")
    _validate_params(
        n_splits=n_splits,
        embargo_hours=embargo_hours,
        rolling_window=rolling_window,
        min_train=min_train,
        threshold=threshold,
        time_stop_bars=time_stop_bars,
    )
    use_files = history_files is not None and len(history_files) > 0
    needs_db = (trade_source in ("journal", "combined")) or (not use_files)
    path: Path | None = Path(db_path) if db_path is not None else None
    if needs_db:
        if path is None:
            raise ValueError(
                "db_path is required when history_files is omitted or journal is read"
            )
        if not path.exists():
            raise FileNotFoundError(f"Database not found: {path}")

    if use_files:
        assert history_files is not None
        candles = _load_candles_from_history_files(history_files)
    else:
        assert path is not None
        candles = _read_candles_by_symbol(path, timeframe=timeframe)

    candidate_trades: list[dict[str, Any]] = []
    if trade_source in ("journal", "combined"):
        assert path is not None
        candidate_trades.extend(_read_closed_trades(path))
    if trade_source in ("backtest", "combined"):
        candidate_trades.extend(
            _simulate_backtest_trades_with_prices(
                candles,
                initial_capital=initial_capital,
                fee_pct=fee_pct,
                slippage_pct=slippage_pct,
            )
        )
    return _assemble_cv_report(
        candles,
        candidate_trades,
        timeframe=timeframe,
        threshold=threshold,
        time_stop_bars=time_stop_bars,
        n_splits=n_splits,
        embargo_hours=embargo_hours,
        rolling_window=rolling_window,
        min_train=min_train,
        initial_capital=initial_capital,
        exit_slippage_pct=slippage_pct,
        regime_config=regime_config,
        trade_source=trade_source,
        db_path=str(path) if (needs_db and path is not None) else None,
        history_files=[str(h) for h in history_files] if use_files else [],
    )


def _assemble_cv_report(
    candles_by_symbol: Mapping[str, pd.DataFrame],
    candidate_trades: Sequence[Mapping[str, Any]],
    *,
    timeframe: str,
    threshold: float,
    time_stop_bars: int,
    n_splits: int,
    embargo_hours: float,
    rolling_window: int,
    min_train: int,
    initial_capital: float,
    exit_slippage_pct: float,
    regime_config: RegimeConfig | None,
    trade_source: str,
    db_path: str | None = None,
    history_files: Sequence[str] = (),
) -> dict[str, Any]:
    """Generate causal OOS p_win stream once, then run all three audits.

    The p_win stream comes from the causal expanding walk-forward
    ``meta_labeling`` pipeline (identical L2 logistic + standardization
    + Platt OOF calibration), aligned to candidate trades the same way
    ``research_scorecard`` aligns them. Every downstream component
    (purged CV, expanding/rolling audit, LOAO) refits models strictly on
    leakage-free subsets of these aligned rows.
    """
    _validate_params(
        n_splits=n_splits,
        embargo_hours=embargo_hours,
        rolling_window=rolling_window,
        min_train=min_train,
        threshold=threshold,
        time_stop_bars=time_stop_bars,
    )
    meta_report = None
    if candles_by_symbol:
        from app.analysis.meta_labeling import (  # local import avoids cycle risk
            build_meta_labeling_report_from_candles,
        )

        meta_report = build_meta_labeling_report_from_candles(
            candles_by_symbol,
            timeframe=timeframe,
            min_train_trades=max(2, min_train),
            probability_threshold=threshold,
            calibrate_probabilities=True,
            regime_config=regime_config,
            backtest_initial_capital=initial_capital,
            backtest_fee_pct=0.10,
            backtest_slippage_pct=0.05,
        )
    predictions = (
        list((meta_report.get("walk_forward") or {}).get("predictions") or [])
        if meta_report is not None
        else []
    )
    rows = _aligned_oos_rows(
        candles_by_symbol,
        candidate_trades,
        predictions,
        regime_config=regime_config,
    )
    if not rows:
        return {
            "advisory_only": True,
            "execution_authority": "none",
            "status": "insufficient_trades",
            "timeframe": timeframe,
            "trade_source": trade_source,
            "aligned_oos_trades": 0,
            "purged_cv": {"status": "insufficient_trades", "folds": [],
                          "aggregate": None, "pooled_brier": None,
                          "pooled_brier_skill": None},
            "expanding_vs_rolling": {"status": "insufficient_trades",
                                     "modes": {}, "verdict": "NEITHER_PROFITABLE"},
            "loao": {"status": "no_trades", "symbols": [],
                     "verdict": "NO_MULTI_ASSET_EDGE"},
            "overall_verdict": "NO_MULTI_ASSET_EDGE",
        }

    purged_cv = run_purged_embargoed_cv(
        rows,
        n_splits=n_splits,
        embargo_hours=embargo_hours,
        min_fold_train=max(_MIN_TRAINING_TRADES, min(min_train, 12)),
        threshold=threshold,
        initial_capital=initial_capital,
        min_train=min_train,
    )
    expanding_vs_rolling = run_expanding_vs_rolling_audit(
        rows,
        candles_by_symbol,
        rolling_window=rolling_window,
        min_train=min_train,
        threshold=threshold,
        time_stop_bars=time_stop_bars,
        initial_capital=initial_capital,
        exit_slippage_pct=exit_slippage_pct,
        regime_config=regime_config,
    )
    loao = run_loao_generalization_audit(
        rows,
        candles_by_symbol,
        threshold=threshold,
        time_stop_bars=time_stop_bars,
        min_train=min_train,
        initial_capital=initial_capital,
        exit_slippage_pct=exit_slippage_pct,
        regime_config=regime_config,
    )
    cv_verdict = "TEMPORALLY_ROBUST"
    agg = purged_cv.get("aggregate")
    if agg is None:
        cv_verdict = "INSUFFICIENT_FOLDS"
    elif agg["fold_consistency_ratio"] >= 0.6 and agg["mean_fold_pnl"] > 0.0:
        cv_verdict = "TEMPORALLY_ROBUST"
    elif agg["mean_fold_pnl"] > 0.0:
        cv_verdict = "MIXED_TEMPORAL_EDGE"
    else:
        cv_verdict = "TEMPORALLY_FRAGILE"
    return {
        "advisory_only": True,
        "execution_authority": "none",
        "status": "ok",
        "timeframe": timeframe,
        "trade_source": trade_source,
        "db_path": db_path,
        "history_files": list(history_files),
        "candle_counts": {k: int(len(v)) for k, v in sorted(candles_by_symbol.items())},
        "aligned_oos_trades": len(rows),
        "parameters": {
            "threshold": float(threshold),
            "time_stop_bars": int(time_stop_bars),
            "n_splits": int(n_splits),
            "embargo_hours": float(embargo_hours),
            "rolling_window": int(rolling_window),
            "min_train": int(min_train),
            "initial_capital": float(initial_capital),
        },
        "purged_cv": purged_cv,
        "expanding_vs_rolling": expanding_vs_rolling,
        "loao": loao,
        "temporal_verdict": cv_verdict,
        "overall_verdict": loao.get("verdict", "NO_MULTI_ASSET_EDGE"),
    }


# ---------------------------------------------------------------------------
# Markdown rendering
# ---------------------------------------------------------------------------
def _fmt_num(val: Any, digits: int = 2) -> str:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f"{float(val):.{digits}f}"
    return "n/a"


def format_walk_forward_cv_markdown(report: Mapping[str, Any]) -> str:
    """5-table scannable Markdown report."""
    params = report.get("parameters", {})
    lines = [
        "# ATLAS Purged & Embargoed Walk-Forward CV + LOAO Generalization Suite",
        "",
        f"Timeframe: `{report.get('timeframe')}` | Source: `{report.get('trade_source')}` "
        f"| Aligned OOS Trades: **{report.get('aligned_oos_trades')}**",
        f"Threshold: `{params.get('threshold')}` | Time-Stop: `{params.get('time_stop_bars')}` bars "
        f"| N-Splits: `{params.get('n_splits')}` | Embargo: `{params.get('embargo_hours')}h` "
        f"| Rolling: `{params.get('rolling_window')}` | Min-Train: `{params.get('min_train')}`",
        "",
        "> Strictly read-only offline research (`advisory_only`, `execution_authority: none`). "
        "No orders are issued and no risk, broker, backtest, or strategy files are modified.",
        "",
        "## 1. Executive Summary & Overall Generalization Verdict",
        "",
        f"- **Temporal verdict:** `{report.get('temporal_verdict')}`",
        f"- **Cross-asset verdict:** `{report.get('overall_verdict')}`",
        "",
    ]
    cv = report.get("purged_cv", {})
    agg = cv.get("aggregate")
    if agg:
        pooled = cv.get("pooled_brier")
        pooled_str = f"{pooled:.4f}" if pooled is not None else "n/a"
        lines.extend(
            [
                f"- Purged CV: {agg['valid_folds']} valid folds, "
                f"{agg['profitable_folds_filtered']} profitable (filtered), "
                f"{agg['folds_beating_baseline']} beat baseline; pooled Brier `{pooled_str}`",
                f"- mean fold PnL `{agg['mean_fold_pnl']:.2f}` "
                f"(std `{agg['std_fold_pnl']:.2f}`, worst `{agg['worst_fold_pnl']:.2f}`), "
                f"consistency `{agg['fold_consistency_ratio']:.0%}`",
            ]
        )
    lines.extend(
        [
            "",
            "## 2. Purged & Embargoed K-Fold CV Breakdown",
            "",
            "| Fold | Status | Raw Train | Purged (overlap) | Embargoed | Clean Train | Test | "
            "Brier | Baseline PnL | Filtered PnL | Max DD % |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for f in cv.get("folds", []):
        lines.append(
            f"| {f['fold']} | `{f['status']}` | {f['raw_train_count']} | "
            f"{f['purged_overlap_count']} | {f['embargoed_count']} | "
            f"{f['clean_train_count']} | {f['test_count']} | "
            f"{_fmt_num(f.get('brier_score'), 4)} | {_fmt_num(f.get('baseline_pnl'))} | "
            f"{_fmt_num(f.get('filtered_pnl'))} | {_fmt_num(f.get('max_drawdown_pct'))} |"
        )
    evr = report.get("expanding_vs_rolling", {})
    lines.extend(
        [
            "",
            "## 3. Anchored Expanding vs. Rolling Sliding Window (Alpha Decay Check)",
            "",
            f"Verdict: **`{evr.get('verdict')}`**",
            "",
            "| Mode | OOS Trades | Total PnL | Filtered PnL | Filtered+Exit PnL | Max DD % | Brier | Survives 2x Fees |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | :---: |",
        ]
    )
    for mode, m in (evr.get("modes") or {}).items():
        lines.append(
            f"| `{mode}` | {m['trades']} | {_fmt_num(m['total_pnl'])} | "
            f"{_fmt_num(m['filtered_pnl'])} | {_fmt_num(m['filtered_plus_exit_pnl'])} | "
            f"{_fmt_num(m['max_drawdown_pct'])} | {_fmt_num(m['brier_score'], 4)} | "
            f"{'YES' if m['survives_2x_fees'] else 'NO'} |"
        )
    loao = report.get("loao", {})
    lines.extend(
        [
            "",
            "## 4. Per-Symbol Attribution & Concentration Risk",
            "",
        ]
    )
    conc = loao.get("concentration")
    if conc:
        lines.append(
            f"HHI `{conc['trade_share_hhi']:.3f}` | Top-1 positive-PnL share "
            f"`{conc['top1_positive_pnl_share']:.1%}` (`{conc['top_symbol']}`) | "
            f"single-asset dependency: **{'YES' if conc['single_asset_dependency'] else 'NO'}**"
        )
        lines.append("")
    header = (
        "| Symbol | Trades | Share | Baseline PnL | Filtered PnL | Filtered+Exit PnL "
        "| Win Rate | Max DD % |\n| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
    )
    lines.append(header)
    for row in loao.get("per_symbol", []):
        lines.append(
            f"| `{row['symbol']}` | {row['trades']} | {_fmt_num(row['share_of_trades'] * 100, 1)}% | "
            f"{_fmt_num(row['baseline_pnl'])} | {_fmt_num(row['filtered_pnl'])} | "
            f"{_fmt_num(row['filtered_plus_exit_pnl'])} | "
            f"{_fmt_num((row['win_rate'] or 0.0) * 100, 1)}% | "
            f"{_fmt_num(row['max_drawdown_pct'])} |"
        )
    lines.extend(
        [
            "",
            "## 5. Leave-One-Asset-Out (LOAO) & Zero-Shot Cross-Asset Transfer",
            "",
            f"LOAO verdict: **`{loao.get('verdict')}`** "
            f"({loao.get('profitable_loao_baskets', 0)}/{len(loao.get('symbols', []))} baskets profitable)",
            "",
            "| Held Out | Remaining Symbols | OOS Trades | Baseline PnL | Filtered+Exit PnL "
            "| Max DD % | 2x Fee | Transfer Trades | Transfer Filtered PnL | Transfer+Exit PnL | Transfer Brier |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | :---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for row in loao.get("loao", []):
        lines.append(
            f"| `{row['held_out_symbol']}` | {len(row['remaining_symbols'])} assets | "
            f"{row['oos_trades']} | {_fmt_num(row['baseline_pnl'])} | "
            f"{_fmt_num(row['filtered_plus_exit_pnl'])} | "
            f"{_fmt_num(row['max_drawdown_pct'])} | "
            f"{'YES' if row['survives_2x_fees'] else 'NO'} | "
            f"{row['transfer_trades']} | {_fmt_num(row['transfer_filtered_pnl'])} | "
            f"{_fmt_num(row['transfer_filtered_plus_exit_pnl'])} | "
            f"{_fmt_num(row['transfer_brier'], 4)} |"
        )
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _write_output_guarded(rendered: str, out_path: Path | str) -> None:
    """Write ``rendered`` to ``out_path``, refusing database extensions."""
    path = Path(out_path)
    if path.suffix.lower() in FORBIDDEN_DB_SUFFIXES:
        raise ValueError(
            f"refusing to write walk-forward CV report into database path: {path}"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(rendered + "\n", encoding="utf-8")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.walk_forward_cv",
        description=(
            "ATLAS strictly read-only Purged & Embargoed Walk-Forward CV "
            "+ LOAO Generalization Suite."
        ),
    )
    parser.add_argument("--db", default="data/atlas.db", help="Path to SQLite DB (read-only).")
    parser.add_argument("--history-files", nargs="+", default=None, help="Optional CSV/JSON OHLCV files.")
    parser.add_argument("--timeframe", default="1h", help="Timeframe label (default: 1h).")
    parser.add_argument(
        "--source", choices=("journal", "backtest", "combined"), default="backtest",
        help="Trade source (default: backtest).",
    )
    parser.add_argument("--threshold", type=float, default=0.30, help="Meta-Labeling p_win threshold.")
    parser.add_argument("--time-stop-bars", type=int, default=12, help="Negative time-stop bar limit.")
    parser.add_argument("--n-splits", type=int, default=5, help="Purged K-Fold splits (>= 2).")
    parser.add_argument("--embargo-hours", type=float, default=24.0, help="Embargo buffer in hours (>= 0).")
    parser.add_argument("--rolling-window", type=int, default=50, help="Rolling training window size.")
    parser.add_argument("--min-train", type=int, default=20, help="Min prior trades for OOS start.")
    parser.add_argument("--initial-capital", type=float, default=10_000.0)
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--output", default=None, help="Optional output file; refuses DB suffixes.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        report = build_walk_forward_cv_from_db(
            db_path=args.db,
            timeframe=args.timeframe,
            trade_source=args.source,
            history_files=args.history_files,
            threshold=args.threshold,
            time_stop_bars=args.time_stop_bars,
            n_splits=args.n_splits,
            embargo_hours=args.embargo_hours,
            rolling_window=args.rolling_window,
            min_train=args.min_train,
            initial_capital=args.initial_capital,
        )
        rendered = (
            json.dumps(report, indent=2, sort_keys=True, allow_nan=False)
            if args.format == "json"
            else format_walk_forward_cv_markdown(report)
        )
        if args.output:
            _write_output_guarded(rendered, args.output)
        print(rendered)
    except (ValueError, FileNotFoundError) as exc:
        print(f"FAIL-CLOSED: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
