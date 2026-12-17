"""Standalone, strictly read-only offline Regime-Aware Meta-Labeling
research module for ATLAS.

Supports analyzing:
- ``journal``: closed trades from ``trade_journal`` in SQLite
- ``backtest``: offline simulated trades from ``BacktestEngine`` on
  historical candles (from SQLite ``market_candles``, multi-week
  ``.csv`` / ``.json`` history files, or in-memory candle frames)
- ``combined``: merged chronological stream of both sources

Reads SQLite exclusively via a read-only URI connection
(``file:...?mode=ro``, ``uri=True``). Never modifies databases or input
files and never imports execution, broker, or risk-mutation paths.

Strict causality:
- Indicators and ``classify_regime`` are computed strictly on the candle
  prefix strictly prior to each trade's ``entry_time``
  (``timestamp < entry_time``), preventing intra-bar and future look-ahead.
- Walk-forward L2-regularized logistic regression trains strictly on
  prior trades ``0 .. i-1`` (ordered by ``entry_time``) before scoring
  trade ``i``.
- Optional out-of-sample Platt scaling fits ``sigmoid(a * z + b)`` strictly
  on prior causal out-of-fold logits ``m0 .. i-1`` (with ``a >= 0.05``
  monotonicity guard and smoothed targets) before calibrating trade ``i``.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import json
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import numpy as np
import pandas as pd

from app.analysis.backtest import BacktestEngine
from app.analysis.indicators import calculate_indicators
from app.analysis.regime import RegimeConfig, classify_regime
from app.analysis.strategy import StrategyEngine

__all__ = [
    "DEFAULT_SWEEP_THRESHOLDS",
    "FEATURE_NAMES",
    "TradeSource",
    "build_meta_labeling_report_from_candles",
    "build_meta_labeling_report_from_db",
    "format_meta_labeling_markdown",
    "main",
]

TradeSource = Literal["journal", "backtest", "combined"]

SUPPORTED_HISTORY_EXTENSIONS: tuple[str, ...] = (".csv", ".json")
FORBIDDEN_DB_SUFFIXES: tuple[str, ...] = (".db", ".sqlite", ".sqlite3")

FEATURE_NAMES: tuple[str, ...] = (
    "momentum_10",
    "ema_spread_pct",
    "volatility_pct",
    "price_vs_sma50_pct",
    "atr_to_cost_ratio",
    "side_trend_alignment",
)

DEFAULT_SWEEP_THRESHOLDS: tuple[float, ...] = (
    0.30,
    0.35,
    0.40,
    0.45,
    0.50,
    0.55,
    0.60,
    0.65,
    0.70,
)

_OHLCV_ALIASES: dict[str, str] = {
    "timestamp": "timestamp",
    "time": "timestamp",
    "date": "timestamp",
    "datetime": "timestamp",
    "open_time": "timestamp",
    "ts": "timestamp",
    "open": "open",
    "o": "open",
    "high": "high",
    "h": "high",
    "low": "low",
    "l": "low",
    "close": "close",
    "c": "close",
    "volume": "volume",
    "vol": "volume",
    "v": "volume",
    "tick_volume": "volume",
}


def _read_only_uri(db_path: Path) -> str:
    abs_path = db_path.resolve()
    posix_path = abs_path.as_posix()
    if posix_path.startswith("//?/"):
        posix_path = posix_path[4:]
    quoted = quote(posix_path, safe="/:")
    return f"file:{quoted}?mode=ro"


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            return None
        parsed = value.to_pydatetime()
    elif isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(float(value)):
            return None
        abs_val = abs(float(value))
        if abs_val >= 1e17:
            sec = float(value) / 1e9
        elif abs_val >= 1e14:
            sec = float(value) / 1e6
        elif abs_val >= 1e11:
            sec = float(value) / 1e3
        else:
            sec = float(value)
        parsed = datetime.fromtimestamp(sec, tz=timezone.utc)
    elif isinstance(value, str) and value.strip():
        raw = value.strip()
        try:
            num = float(raw)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                return None
        else:
            return _parse_timestamp(num)
    else:
        return None

    if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }


def _read_closed_trades(db_path: Path) -> list[dict[str, Any]]:
    conn = sqlite3.connect(_read_only_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        if "trade_journal" not in _table_names(conn):
            return []
        rows = conn.execute(
            "SELECT * FROM trade_journal WHERE status = 'CLOSED'"
        ).fetchall()
        records: list[dict[str, Any]] = []
        for row in rows:
            rec = dict(row)
            rec["_source"] = "journal"
            records.append(rec)
        return records
    finally:
        conn.close()


def _read_candles_by_symbol(
    db_path: Path,
    *,
    timeframe: str,
) -> dict[str, pd.DataFrame]:
    conn = sqlite3.connect(_read_only_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        if "market_candles" not in _table_names(conn):
            return {}
        rows = conn.execute(
            """
            SELECT symbol, timestamp, open, high, low, close, volume
            FROM market_candles
            WHERE timeframe = ?
            ORDER BY timestamp ASC
            """,
            (timeframe,),
        ).fetchall()
    finally:
        conn.close()

    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        rec = dict(row)
        symbol = str(rec.get("symbol") or "").strip().upper()
        ts = _parse_timestamp(rec.get("timestamp"))
        o = _to_float(rec.get("open"))
        h = _to_float(rec.get("high"))
        l = _to_float(rec.get("low"))
        c = _to_float(rec.get("close"))
        v = _to_float(rec.get("volume"))
        if not symbol or ts is None or None in (o, h, l, c, v):
            continue
        grouped.setdefault(symbol, []).append(
            {
                "timestamp": ts,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": v,
            }
        )

    result: dict[str, pd.DataFrame] = {}
    for symbol, records in grouped.items():
        df = pd.DataFrame(records)
        df = df.sort_values("timestamp").drop_duplicates(
            subset=["timestamp"], keep="last"
        )
        df = df.reset_index(drop=True)
        result[symbol] = df
    return result


def _parse_history_file_spec(entry: str | Path) -> tuple[str | None, Path]:
    explicit_symbol: str | None = None
    if isinstance(entry, str):
        raw = entry.strip()
        if not raw:
            raise ValueError("history file path cannot be empty")
        if "=" in raw and not Path(raw).exists():
            sym_part, path_part = raw.split("=", 1)
            sym_clean = sym_part.strip().upper()
            if not sym_clean:
                raise ValueError(f"empty symbol prefix in history spec: {entry!r}")
            explicit_symbol = sym_clean
            raw = path_part.strip()
        resolved = Path(raw)
    elif isinstance(entry, Path):
        resolved = entry
    else:
        raise TypeError("history_files items must be str or pathlib.Path")

    suffix = resolved.suffix.lower()
    if suffix in FORBIDDEN_DB_SUFFIXES:
        raise ValueError(f"refusing to read database file as OHLCV history: {resolved}")
    if suffix not in SUPPORTED_HISTORY_EXTENSIONS:
        raise ValueError(
            f"unsupported history file extension {suffix!r} for {resolved}; "
            f"expected one of {SUPPORTED_HISTORY_EXTENSIONS}"
        )
    if not resolved.exists():
        raise FileNotFoundError(f"history file not found: {resolved}")
    if not resolved.is_file():
        raise ValueError(f"history path is not a regular file: {resolved}")
    return explicit_symbol, resolved


def _infer_symbol_from_filename(path: Path) -> str:
    stem = path.stem.strip()
    token = stem.split("_")[0].strip().upper()
    if not token:
        raise ValueError(f"cannot infer symbol from filename: {path.name!r}")
    return token


def _load_raw_history_table(path: Path) -> tuple[pd.DataFrame, str | None]:
    suffix = path.suffix.lower()
    top_symbol: str | None = None
    if suffix == ".csv":
        raw_df = pd.read_csv(path)
    else:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, list):
            raw_df = pd.DataFrame(payload)
        elif isinstance(payload, dict):
            raw_sym = payload.get("symbol")
            if isinstance(raw_sym, str) and raw_sym.strip():
                top_symbol = raw_sym.strip().upper()
            rows_obj = None
            for key in ("candles", "data", "rows", "ohlcv"):
                if isinstance(payload.get(key), list):
                    rows_obj = payload[key]
                    break
            if rows_obj is None:
                raise ValueError(
                    f"{path}: JSON object must contain a list under 'candles', 'data', 'rows', or 'ohlcv'"
                )
            raw_df = pd.DataFrame(rows_obj)
        else:
            raise ValueError(f"{path}: JSON root must be a list or object")
    return raw_df, top_symbol


def _normalize_history_dataframe(
    raw_df: pd.DataFrame,
    *,
    source_label: str,
    default_symbol: str,
) -> dict[str, pd.DataFrame]:
    if raw_df.empty:
        raise ValueError(f"{source_label}: file contains zero rows")

    rename_map: dict[str, str] = {}
    seen_targets: dict[str, str] = {}
    symbol_col: str | None = None

    for orig_col in raw_df.columns:
        key = str(orig_col).strip().lower()
        if key == "symbol":
            symbol_col = str(orig_col)
            continue
        canonical = _OHLCV_ALIASES.get(key)
        if canonical is None:
            continue
        if canonical in seen_targets:
            raise ValueError(
                f"{source_label}: ambiguous columns {seen_targets[canonical]!r} and {orig_col!r} "
                f"both map to {canonical!r}"
            )
        seen_targets[canonical] = str(orig_col)
        rename_map[str(orig_col)] = canonical

    required = ("timestamp", "open", "high", "low", "close", "volume")
    missing = [col for col in required if col not in seen_targets]
    if missing:
        raise ValueError(f"{source_label}: missing required OHLCV columns {missing}")

    work = raw_df.rename(columns=rename_map).copy()
    if symbol_col is not None:
        syms = work[symbol_col].fillna("").astype(str).str.strip().str.upper()
        work["_symbol"] = syms.where(syms != "", default_symbol)
    else:
        work["_symbol"] = default_symbol

    parsed_ts = [_parse_timestamp(val) for val in work["timestamp"].tolist()]
    if any(ts is None for ts in parsed_ts):
        raise ValueError(f"{source_label}: timestamp column contains unparseable values")
    work["timestamp"] = parsed_ts

    for price_col in ("open", "high", "low", "close"):
        nums = pd.to_numeric(work[price_col], errors="coerce")
        if nums.isna().any() or not nums.map(math.isfinite).all():
            raise ValueError(f"{source_label}: column {price_col!r} contains non-finite or missing values")
        if (nums <= 0.0).any():
            raise ValueError(f"{source_label}: column {price_col!r} contains non-positive prices")
        work[price_col] = nums.astype(float)

    vols = pd.to_numeric(work["volume"], errors="coerce")
    if vols.isna().any() or not vols.map(math.isfinite).all():
        raise ValueError(f"{source_label}: column 'volume' contains non-finite or missing values")
    if (vols < 0.0).any():
        raise ValueError(f"{source_label}: column 'volume' contains negative values")
    work["volume"] = vols.astype(float)

    grouped: dict[str, pd.DataFrame] = {}
    for symbol, group in work.groupby("_symbol", sort=True):
        sym_str = str(symbol).strip().upper()
        clean = (
            group.loc[:, ["timestamp", "open", "high", "low", "close", "volume"]]
            .sort_values("timestamp", ascending=True, kind="mergesort")
            .drop_duplicates(subset=["timestamp"], keep="last")
            .reset_index(drop=True)
        )
        grouped[sym_str] = clean
    return grouped


def _load_candles_from_history_files(
    history_files: Sequence[str | Path],
) -> dict[str, pd.DataFrame]:
    if not history_files:
        raise ValueError("history_files cannot be empty")

    merged: dict[str, list[pd.DataFrame]] = {}
    for entry in history_files:
        explicit_symbol, resolved = _parse_history_file_spec(entry)
        raw_df, top_symbol = _load_raw_history_table(resolved)
        default_symbol = (
            explicit_symbol
            or top_symbol
            or _infer_symbol_from_filename(resolved)
        )
        per_symbol = _normalize_history_dataframe(
            raw_df,
            source_label=str(resolved),
            default_symbol=default_symbol,
        )
        if explicit_symbol is not None:
            combined_df = pd.concat(list(per_symbol.values()), ignore_index=True)
            merged.setdefault(explicit_symbol, []).append(combined_df)
        else:
            for sym, df in per_symbol.items():
                merged.setdefault(sym, []).append(df)

    result: dict[str, pd.DataFrame] = {}
    for sym in sorted(merged):
        df = pd.concat(merged[sym], ignore_index=True)
        df = (
            df.sort_values("timestamp", ascending=True, kind="mergesort")
            .drop_duplicates(subset=["timestamp"], keep="last")
            .reset_index(drop=True)
        )
        result[sym] = df
    return result


def _normalize_in_memory_candles(
    candles_by_symbol: Mapping[str, pd.DataFrame],
) -> dict[str, pd.DataFrame]:
    if not isinstance(candles_by_symbol, Mapping) or not candles_by_symbol:
        raise ValueError("candles_by_symbol must be a non-empty mapping of symbol -> DataFrame")

    normalized: dict[str, pd.DataFrame] = {}
    for raw_symbol, df in candles_by_symbol.items():
        symbol = str(raw_symbol).strip().upper()
        if not symbol:
            raise ValueError("candles_by_symbol contains an empty symbol key")
        if not isinstance(df, pd.DataFrame):
            raise TypeError(f"candles_by_symbol[{symbol!r}] must be a pandas DataFrame")
        if df.empty:
            continue
        per_symbol = _normalize_history_dataframe(
            df,
            source_label=f"in_memory:{symbol}",
            default_symbol=symbol,
        )
        combined = pd.concat(list(per_symbol.values()), ignore_index=True)
        combined = (
            combined.sort_values("timestamp", ascending=True, kind="mergesort")
            .drop_duplicates(subset=["timestamp"], keep="last")
            .reset_index(drop=True)
        )
        normalized[symbol] = combined
    return normalized


def _simulate_backtest_trades(
    candles_by_symbol: dict[str, pd.DataFrame],
    *,
    initial_capital: float = 10_000.0,
    fee_pct: float = 0.10,
    slippage_pct: float = 0.05,
    stop_loss_atr: float | None = 1.5,
    take_profit_atr: float | None = 3.0,
    buy_threshold: float = 0.60,
    sell_threshold: float = -0.60,
) -> list[dict[str, Any]]:
    """Run read-only offline BacktestEngine per symbol to generate trades."""
    strategy = StrategyEngine(
        buy_threshold=buy_threshold,
        sell_threshold=sell_threshold,
    )
    engine = BacktestEngine(
        strategy=strategy,
        initial_capital=initial_capital,
        fee_pct=fee_pct,
        slippage_pct=slippage_pct,
        stop_loss_atr=stop_loss_atr,
        take_profit_atr=take_profit_atr,
    )

    simulated: list[dict[str, Any]] = []
    round_trip_fee_rate = 2.0 * float(fee_pct) / 100.0

    for symbol in sorted(candles_by_symbol):
        raw_df = candles_by_symbol[symbol]
        if raw_df.empty:
            continue
        try:
            features_df = calculate_indicators(raw_df.copy())
            bt_result = engine.run(symbol, features_df)
        except (ValueError, TypeError, KeyError):
            continue

        for trade in bt_result.trades:
            pnl_amount = float(trade.pnl_amount)
            pnl_pct = float(trade.pnl_pct)
            if abs(pnl_pct) > 1e-9:
                implied_notional = abs(pnl_amount / (pnl_pct / 100.0))
            else:
                implied_notional = float(initial_capital)
            est_fee = implied_notional * round_trip_fee_rate

            simulated.append(
                {
                    "symbol": str(trade.symbol).strip().upper(),
                    "side": str(trade.side).strip().upper(),
                    "entry_time": trade.entry_time,
                    "exit_time": trade.exit_time,
                    "pnl": pnl_amount,
                    "fee": float(est_fee),
                    "exit_reason": str(trade.exit_reason),
                    "_source": "backtest",
                }
            )
    return simulated


def _side_trend_alignment(side: str, trend_direction: str) -> float:
    if trend_direction == "NEUTRAL":
        return 0.0
    if (side == "LONG" and trend_direction == "UP") or (
        side == "SHORT" and trend_direction == "DOWN"
    ):
        return 1.0
    return -1.0


def _sigmoid(logit: float) -> float:
    clipped = float(np.clip(float(logit), -30.0, 30.0))
    return float(1.0 / (1.0 + math.exp(-clipped)))


def _prob_to_logit(prob: float) -> float:
    p = float(np.clip(float(prob), 1e-6, 1.0 - 1e-6))
    return float(math.log(p / (1.0 - p)))


def _fit_predict_logistic_l2(
    x_train: np.ndarray,
    y_train: np.ndarray,
    x_test: np.ndarray,
    *,
    l2_penalty: float = 1.0,
    learning_rate: float = 0.2,
    steps: int = 400,
) -> tuple[float, float, np.ndarray]:
    """Deterministic L2-regularized logistic regression (NumPy-only).

    Returns ``(raw_logit, raw_p_win, standardized_weights)``.
    """
    n_samples, n_features = x_train.shape
    positives = float(np.sum(y_train))
    if positives <= 0.0 or positives >= float(n_samples):
        prior = float((positives + 1.0) / (float(n_samples) + 2.0))
        return _prob_to_logit(prior), prior, np.zeros(n_features, dtype=float)

    mean = np.mean(x_train, axis=0)
    std = np.std(x_train, axis=0)
    std = np.where(std > 1e-12, std, 1.0)

    x_tr = (x_train - mean) / std
    x_te = (x_test - mean) / std

    w = np.zeros(n_features, dtype=float)
    b = 0.0

    inv_n = 1.0 / float(n_samples)
    for _ in range(steps):
        logits = np.clip(x_tr @ w + b, -30.0, 30.0)
        preds = 1.0 / (1.0 + np.exp(-logits))
        error = preds - y_train
        grad_w = (x_tr.T @ error) * inv_n + (l2_penalty * inv_n) * w
        grad_b = float(np.mean(error))
        w -= learning_rate * grad_w
        b -= learning_rate * grad_b

    test_logit = float(np.clip(float(x_te @ w + b), -30.0, 30.0))
    return test_logit, _sigmoid(test_logit), w.copy()


def _fit_platt_scaler(
    oof_logits: np.ndarray,
    oof_labels: np.ndarray,
    *,
    l2_slope: float = 2.0,
    l2_intercept: float = 0.5,
    learning_rate: float = 0.15,
    steps: int = 300,
) -> tuple[float, float, bool]:
    """Fit causal Platt scaling ``sigmoid(a * z + b)`` on prior OOF logits.

    Uses Platt (1999) Bayesian target smoothing and L2 regularization anchored
    toward identity ``(a=1.0, b=0.0)`` with monotonicity guard ``a >= 0.05``.
    Returns ``(a, b, is_active)``.
    """
    n = int(len(oof_logits))
    if n < 6:
        return 1.0, 0.0, False

    n_pos = float(np.sum(oof_labels))
    n_neg = float(n) - n_pos
    if n_pos < 2.0 or n_neg < 2.0:
        return 1.0, 0.0, False

    z = np.clip(oof_logits.astype(float), -15.0, 15.0)
    if float(np.std(z)) <= 1e-9:
        return 1.0, 0.0, False

    t_pos = (n_pos + 1.0) / (n_pos + 2.0)
    t_neg = 1.0 / (n_neg + 2.0)
    targets = np.where(oof_labels > 0.5, t_pos, t_neg)

    a = 1.0
    b = 0.0
    inv_n = 1.0 / float(n)
    for _ in range(steps):
        scaled = np.clip(a * z + b, -30.0, 30.0)
        preds = 1.0 / (1.0 + np.exp(-scaled))
        err = preds - targets
        grad_a = float(np.dot(err, z)) * inv_n + (l2_slope * inv_n) * (a - 1.0)
        grad_b = float(np.mean(err)) + (l2_intercept * inv_n) * b
        a = max(0.05, a - learning_rate * grad_a)
        b -= learning_rate * grad_b

    return float(a), float(b), True


def _summarize_subset(rows: list[dict[str, Any]]) -> dict[str, Any]:
    count = len(rows)
    if count == 0:
        return {
            "trades": 0,
            "wins": 0,
            "win_rate": None,
            "total_pnl": 0.0,
            "total_fee": 0.0,
            "avg_pnl": None,
        }
    wins = sum(1 for r in rows if r["label"] == 1)
    total_pnl = sum(float(r["pnl"]) for r in rows)
    total_fee = sum(float(r["fee"]) for r in rows)
    return {
        "trades": count,
        "wins": wins,
        "win_rate": wins / count,
        "total_pnl": total_pnl,
        "total_fee": total_fee,
        "avg_pnl": total_pnl / count,
    }


def _summarize_p_win_distribution(
    predictions: list[dict[str, Any]],
    *,
    threshold: float,
) -> dict[str, Any]:
    if not predictions:
        return {
            "count": 0,
            "min": None,
            "p25": None,
            "median": None,
            "mean": None,
            "p75": None,
            "max": None,
            "above_threshold": 0,
        }
    probs = np.array([float(p["p_win"]) for p in predictions], dtype=float)
    return {
        "count": int(len(probs)),
        "min": float(np.min(probs)),
        "p25": float(np.percentile(probs, 25)),
        "median": float(np.median(probs)),
        "mean": float(np.mean(probs)),
        "p75": float(np.percentile(probs, 75)),
        "max": float(np.max(probs)),
        "above_threshold": int(np.sum(probs >= float(threshold))),
    }


def _summarize_calibration(
    predictions: list[dict[str, Any]],
    *,
    method: str = "platt_oof",
) -> dict[str, Any]:
    if not predictions:
        return {
            "method": method,
            "count": 0,
            "active_calibrated_steps": 0,
            "brier_score": None,
            "raw_brier_score": None,
            "brier_improvement": None,
            "baseline_brier_score": None,
            "brier_skill_score": None,
            "raw_brier_skill_score": None,
            "mean_predicted_prob": None,
            "raw_mean_predicted_prob": None,
            "observed_win_rate": None,
            "calibration_gap": None,
            "raw_calibration_gap": None,
            "quality": "insufficient_data",
        }
    probs = np.array([float(p["p_win"]) for p in predictions], dtype=float)
    raw_probs = np.array(
        [float(p.get("raw_p_win", p["p_win"])) for p in predictions], dtype=float
    )
    outcomes = np.array([float(p["label"]) for p in predictions], dtype=float)

    brier_score = float(np.mean((probs - outcomes) ** 2))
    raw_brier_score = float(np.mean((raw_probs - outcomes) ** 2))
    brier_improvement = float(raw_brier_score - brier_score)

    observed_win_rate = float(np.mean(outcomes))
    mean_pred = float(np.mean(probs))
    raw_mean_pred = float(np.mean(raw_probs))
    calibration_gap = float(mean_pred - observed_win_rate)
    raw_calibration_gap = float(raw_mean_pred - observed_win_rate)
    baseline_brier = float(np.mean((observed_win_rate - outcomes) ** 2))

    if baseline_brier > 1e-12:
        brier_skill_score: float | None = float(
            1.0 - (brier_score / baseline_brier)
        )
        raw_brier_skill_score: float | None = float(
            1.0 - (raw_brier_score / baseline_brier)
        )
    else:
        brier_skill_score = None
        raw_brier_skill_score = None

    active_steps = sum(
        1 for p in predictions if bool(p.get("platt_calibrated", False))
    )

    if (
        brier_skill_score is not None
        and brier_skill_score > 0.0
        and brier_score < 0.25
    ):
        quality = "calibrated_skillful"
    elif brier_score < 0.25:
        quality = "acceptable_low_skill"
    else:
        quality = "uncalibrated_or_noisy"

    return {
        "method": method,
        "count": int(len(predictions)),
        "active_calibrated_steps": int(active_steps),
        "brier_score": brier_score,
        "raw_brier_score": raw_brier_score,
        "brier_improvement": brier_improvement,
        "baseline_brier_score": baseline_brier,
        "brier_skill_score": brier_skill_score,
        "raw_brier_skill_score": raw_brier_skill_score,
        "mean_predicted_prob": mean_pred,
        "raw_mean_predicted_prob": raw_mean_pred,
        "observed_win_rate": observed_win_rate,
        "calibration_gap": calibration_gap,
        "raw_calibration_gap": raw_calibration_gap,
        "quality": quality,
    }


def _build_advisory_digest(
    *,
    timeframe: str,
    trade_source: str,
    by_regime: dict[str, dict[str, Any]],
    walk_forward: dict[str, Any],
) -> dict[str, Any]:
    strongest_regime: str | None = None
    weakest_regime: str | None = None
    if by_regime:
        ranked_regimes = sorted(
            by_regime.items(),
            key=lambda kv: (float(kv[1]["total_pnl"]), kv[0]),
        )
        weakest_regime = ranked_regimes[0][0]
        strongest_regime = ranked_regimes[-1][0]

    weights = walk_forward.get("feature_weights") or []
    top_driver: dict[str, Any] | None = None
    if weights:
        w0 = weights[0]
        top_driver = {
            "feature": str(w0["feature"]),
            "mean_weight": float(w0["mean_weight"]),
            "mean_abs_weight": float(w0["mean_abs_weight"]),
            "positive_steps": int(w0["positive_steps"]),
            "total_steps": int(w0["total_steps"]),
        }

    wf_status = str(walk_forward.get("status") or "unknown")
    calibration = walk_forward.get("calibration") or _summarize_calibration([])
    cal_quality = str(calibration.get("quality") or "insufficient_data")

    notes: list[str] = []
    if strongest_regime is not None and weakest_regime is not None:
        s_stats = by_regime[strongest_regime]
        w_stats = by_regime[weakest_regime]
        notes.append(
            f"Regime spread ({timeframe}): strongest={strongest_regime} "
            f"(PnL {float(s_stats['total_pnl']):.2f}, {int(s_stats['trades'])} trades), "
            f"weakest={weakest_regime} (PnL {float(w_stats['total_pnl']):.2f}, {int(w_stats['trades'])} trades)."
        )

    if wf_status != "ok":
        headline = (
            f"Insufficient matched trades on {timeframe} ({trade_source}) for walk-forward "
            f"scoring; regime breakdown remains available for offline review."
        )
        oos_net_pnl_delta = 0.0
        oos_fee_saved = 0.0
        oos_fee_saved_pct: float | None = None
    else:
        thr = float(walk_forward.get("probability_threshold") or 0.55)
        base = walk_forward.get("baseline_oos") or _summarize_subset([])
        filt = walk_forward.get("filtered_oos") or _summarize_subset([])
        base_trades = int(base["trades"])
        filt_trades = int(filt["trades"])
        base_pnl = float(base["total_pnl"])
        filt_pnl = float(filt["total_pnl"])
        base_fee = float(base["total_fee"])
        filt_fee = float(filt["total_fee"])
        oos_net_pnl_delta = float(filt_pnl - base_pnl)
        oos_fee_saved = float(base_fee - filt_fee)
        oos_fee_saved_pct = (
            float(oos_fee_saved / base_fee) if base_fee > 0.0 else None
        )

        headline = (
            f"Offline filter (p_win >= {thr:.2f}) on {timeframe} retained "
            f"{filt_trades}/{base_trades} OOS trades, shifting OOS PnL from "
            f"{base_pnl:.2f} to {filt_pnl:.2f} and reducing fees by {oos_fee_saved:.2f}."
        )
        if top_driver is not None:
            notes.append(
                f"Primary causal driver: `{top_driver['feature']}` "
                f"(mean weight {top_driver['mean_weight']:+.3f}, positive in "
                f"{top_driver['positive_steps']}/{top_driver['total_steps']} OOS steps)."
            )
        brier = calibration.get("brier_score")
        raw_brier = calibration.get("raw_brier_score")
        bss = calibration.get("brier_skill_score")
        if isinstance(brier, (int, float)):
            bss_str = f"{float(bss):+.3f}" if isinstance(bss, (int, float)) else "n/a"
            raw_str = f"{float(raw_brier):.3f}" if isinstance(raw_brier, (int, float)) else "n/a"
            notes.append(
                f"OOS calibration [{calibration.get('method', 'platt_oof')}] ({cal_quality}): "
                f"Brier={float(brier):.3f} (raw={raw_str}), BSS={bss_str}, "
                f"gap={float(calibration['calibration_gap']):+.3f}."
            )

    notes.append(
        "Read-only advisory boundary: no orders are issued and execution, broker, "
        "and risk parameters remain untouched."
    )

    return {
        "mode": "read_only_advisory",
        "execution_authority": "none",
        "timeframe": timeframe,
        "trade_source": trade_source,
        "status": wf_status,
        "headline": headline,
        "strongest_regime": strongest_regime,
        "weakest_regime": weakest_regime,
        "top_driver": top_driver,
        "oos_net_pnl_delta": oos_net_pnl_delta,
        "oos_fee_saved": oos_fee_saved,
        "oos_fee_saved_pct": oos_fee_saved_pct,
        "calibration_quality": cal_quality,
        "notes": notes,
    }


def _summarize_feature_weights(
    weight_history: list[np.ndarray],
    feature_names: Sequence[str],
) -> list[dict[str, Any]]:
    if not weight_history:
        return []
    mat = np.vstack(weight_history)
    n_steps = mat.shape[0]
    summary: list[dict[str, Any]] = []
    for idx, name in enumerate(feature_names):
        col = mat[:, idx]
        pos_steps = int(np.sum(col > 0.0))
        neg_steps = int(np.sum(col < 0.0))
        summary.append(
            {
                "feature": str(name),
                "mean_weight": float(np.mean(col)),
                "latest_weight": float(col[-1]),
                "std_weight": float(np.std(col)),
                "mean_abs_weight": float(np.mean(np.abs(col))),
                "positive_steps": pos_steps,
                "negative_steps": neg_steps,
                "total_steps": int(n_steps),
                "positive_fraction": float(pos_steps / n_steps),
            }
        )
    summary.sort(key=lambda item: (-item["mean_abs_weight"], item["feature"]))
    return summary


def _build_threshold_sweep(
    oos_rows: list[dict[str, Any]],
    predictions: list[dict[str, Any]],
    *,
    thresholds: Sequence[float],
    active_threshold: float,
) -> list[dict[str, Any]]:
    if not oos_rows or not predictions:
        return []

    unique_thresholds = sorted(
        {round(float(t), 6) for t in (*thresholds, float(active_threshold))}
    )
    total_oos = len(oos_rows)
    baseline_wins = sum(1 for r in oos_rows if r["label"] == 1)
    baseline_win_rate = baseline_wins / total_oos
    baseline_fee = sum(float(r["fee"]) for r in oos_rows)

    sweep: list[dict[str, Any]] = []
    for thr in unique_thresholds:
        kept = [
            row
            for row, pred in zip(oos_rows, predictions)
            if float(pred["p_win"]) >= thr
        ]
        stats = _summarize_subset(kept)
        fee_saved_pct = (
            1.0 - (float(stats["total_fee"]) / baseline_fee)
            if baseline_fee > 0.0
            else None
        )
        sweep.append(
            {
                "threshold": thr,
                "edge_vs_prior": float(thr - baseline_win_rate),
                "is_active": math.isclose(thr, float(active_threshold), rel_tol=0.0, abs_tol=1e-9),
                "trades": stats["trades"],
                "kept_pct": stats["trades"] / total_oos,
                "wins": stats["wins"],
                "win_rate": stats["win_rate"],
                "total_pnl": stats["total_pnl"],
                "total_fee": stats["total_fee"],
                "fee_reduction_pct": fee_saved_pct,
                "avg_pnl": stats["avg_pnl"],
            }
        )
    return sweep


def _validate_sweep_thresholds(thresholds: Sequence[float]) -> tuple[float, ...]:
    if not thresholds:
        raise ValueError("sweep_thresholds cannot be empty")
    cleaned: list[float] = []
    for raw in thresholds:
        if isinstance(raw, bool):
            raise ValueError("sweep_thresholds entries must be floats in (0, 1)")
        val = float(raw)
        if not math.isfinite(val) or not (0.0 < val < 1.0):
            raise ValueError(f"sweep threshold must be finite and in (0, 1), got {raw!r}")
        cleaned.append(val)
    return tuple(cleaned)


def _evaluate_meta_labeling(
    *,
    candles_by_symbol: dict[str, pd.DataFrame],
    trades: list[dict[str, Any]],
    journal_count: int,
    backtest_count: int,
    db_path: str | None,
    history_files: list[str],
    timeframe: str,
    trade_source: TradeSource,
    round_trip_cost_pct: float,
    min_train_trades: int,
    probability_threshold: float,
    validated_sweep: tuple[float, ...],
    l2_penalty: float,
    calibrate_probabilities: bool,
    regime_config: RegimeConfig | None,
    purge_open_trades: bool = True,
) -> dict[str, Any]:
    # Sort trades chronologically by entry_time for strict walk-forward.
    parsed_trades: list[tuple[datetime, str, int, dict[str, Any]]] = []
    for idx, record in enumerate(trades):
        entry_dt = _parse_timestamp(record.get("entry_time"))
        if entry_dt is None:
            continue
        symbol_key = str(record.get("symbol") or "").strip().upper()
        parsed_trades.append((entry_dt, symbol_key, idx, record))
    parsed_trades.sort(key=lambda item: (item[0], item[1], item[2]))

    matched_rows: list[dict[str, Any]] = []
    for entry_dt, _, _, record in parsed_trades:
        symbol = str(record.get("symbol") or "").strip().upper()
        side = str(record.get("side") or "").strip().upper()
        pnl = _to_float(record.get("pnl"))
        fee = _to_float(record.get("fee")) or 0.0
        source_tag = str(record.get("_source") or "journal")
        if side not in ("LONG", "SHORT") or pnl is None:
            continue

        candles_df = candles_by_symbol.get(symbol)
        if candles_df is None or candles_df.empty:
            continue

        # Strict causal prefix: only candles strictly prior to entry_time.
        prefix = candles_df[candles_df["timestamp"] < entry_dt]
        if prefix.empty:
            continue

        try:
            ind_df = calculate_indicators(prefix.copy())
            snapshot = classify_regime(ind_df, config=regime_config)
        except (ValueError, TypeError, KeyError):
            continue

        exit_dt = _parse_timestamp(record.get("exit_time"))
        if exit_dt is not None and exit_dt < entry_dt:
            exit_dt = None

        momentum_10 = float(ind_df.iloc[-1]["momentum_10"])
        atr_to_cost = snapshot.atr_pct / float(round_trip_cost_pct)
        alignment = _side_trend_alignment(side, snapshot.trend_direction)

        matched_rows.append(
            {
                "symbol": symbol,
                "side": side,
                "source": source_tag,
                "entry_dt": entry_dt,
                "exit_dt": exit_dt,
                "entry_time": entry_dt.isoformat(),
                "pnl": float(pnl),
                "fee": float(fee),
                "label": 1 if pnl > 0.0 else 0,
                "regime": snapshot.regime,
                "trend_direction": snapshot.trend_direction,
                "features": [
                    momentum_10,
                    float(snapshot.ema_spread_pct),
                    float(snapshot.volatility_pct),
                    float(snapshot.price_vs_sma50_pct),
                    float(atr_to_cost),
                    float(alignment),
                ],
            }
        )

    # Per-regime performance breakdown.
    regime_groups: dict[str, list[dict[str, Any]]] = {}
    for row in matched_rows:
        regime_groups.setdefault(row["regime"], []).append(row)

    by_regime = {
        regime: _summarize_subset(regime_groups[regime])
        for regime in sorted(regime_groups)
    }

    cal_method = "platt_oof" if calibrate_probabilities else "none"

    # Walk-forward out-of-sample evaluation.
    if len(matched_rows) <= min_train_trades:
        p_win_dist = _summarize_p_win_distribution(
            [], threshold=probability_threshold
        )
        calibration = _summarize_calibration([], method=cal_method)
        walk_forward: dict[str, Any] = {
            "status": "insufficient_trades_for_walk_forward",
            "min_train_trades": min_train_trades,
            "matched_trades": len(matched_rows),
            "oos_trades": 0,
            "probability_threshold": probability_threshold,
            "calibrate_probabilities": bool(calibrate_probabilities),
            "purge_open_trades": bool(purge_open_trades),
            "purged_open_trade_refs": 0,
            "missing_exit_time_trades": sum(
                1 for row in matched_rows if row["exit_dt"] is None
            ),
            "baseline_oos": _summarize_subset([]),
            "filtered_oos": _summarize_subset([]),
            "p_win_distribution": p_win_dist,
            "calibration": calibration,
            "feature_weights": [],
            "threshold_sweep": [],
            "predictions": [],
        }
    else:
        feature_matrix = np.array(
            [row["features"] for row in matched_rows], dtype=float
        )
        labels = np.array([row["label"] for row in matched_rows], dtype=float)

        # Build causal expanding OOF logit stream for Platt calibration without lookahead.
        inner_start = max(2, min(6, min_train_trades // 2))
        oof_logit_stream: list[float] = []
        oof_label_stream: list[float] = []
        pending_oof: list[tuple[datetime, float, float]] = []
        purged_open_refs_total = 0
        missing_exit_trades = sum(
            1 for r in matched_rows if r["exit_dt"] is None
        )

        if calibrate_probabilities:
            for k in range(inner_start, min_train_trades):
                if purge_open_trades:
                    cur_entry = matched_rows[k]["entry_dt"]
                    closed_idx = [
                        j
                        for j in range(k)
                        if matched_rows[j]["exit_dt"] is not None
                        and matched_rows[j]["exit_dt"] < cur_entry
                    ]
                    if len(closed_idx) < 2:
                        continue
                    z_k, _, _ = _fit_predict_logistic_l2(
                        feature_matrix[closed_idx],
                        labels[closed_idx],
                        feature_matrix[k],
                        l2_penalty=l2_penalty,
                    )
                    ex_k = matched_rows[k]["exit_dt"]
                    if ex_k is not None:
                        pending_oof.append((ex_k, float(z_k), float(labels[k])))
                else:
                    z_k, _, _ = _fit_predict_logistic_l2(
                        feature_matrix[:k],
                        labels[:k],
                        feature_matrix[k],
                        l2_penalty=l2_penalty,
                    )
                    oof_logit_stream.append(z_k)
                    oof_label_stream.append(float(labels[k]))

        oos_rows: list[dict[str, Any]] = []
        filtered_rows: list[dict[str, Any]] = []
        predictions: list[dict[str, Any]] = []
        weight_history: list[np.ndarray] = []

        for i in range(min_train_trades, len(matched_rows)):
            row = matched_rows[i]
            if purge_open_trades:
                cur_entry = row["entry_dt"]
                # Release pending OOF logits only after exit_dt < cur_entry.
                if calibrate_probabilities and pending_oof:
                    still_pending: list[tuple[datetime, float, float]] = []
                    for ex_dt, z_val, y_val in pending_oof:
                        if ex_dt < cur_entry:
                            oof_logit_stream.append(z_val)
                            oof_label_stream.append(y_val)
                        else:
                            still_pending.append((ex_dt, z_val, y_val))
                    pending_oof = still_pending

                train_idx = [
                    j
                    for j in range(i)
                    if matched_rows[j]["exit_dt"] is not None
                    and matched_rows[j]["exit_dt"] < cur_entry
                ]
                purged_open_refs_total += i - len(train_idx)
                if train_idx:
                    raw_logit, raw_p_win, weights = _fit_predict_logistic_l2(
                        feature_matrix[train_idx],
                        labels[train_idx],
                        feature_matrix[i],
                        l2_penalty=l2_penalty,
                    )
                else:
                    raw_logit = 0.0
                    raw_p_win = 0.5
                    weights = np.zeros(len(FEATURE_NAMES), dtype=float)
            else:
                raw_logit, raw_p_win, weights = _fit_predict_logistic_l2(
                    feature_matrix[:i],
                    labels[:i],
                    feature_matrix[i],
                    l2_penalty=l2_penalty,
                )
            weight_history.append(weights)

            if calibrate_probabilities:
                platt_a, platt_b, platt_active = _fit_platt_scaler(
                    np.array(oof_logit_stream, dtype=float),
                    np.array(oof_label_stream, dtype=float),
                )
                p_win = (
                    _sigmoid(platt_a * raw_logit + platt_b)
                    if platt_active
                    else raw_p_win
                )
                if purge_open_trades:
                    if row["exit_dt"] is not None:
                        pending_oof.append(
                            (row["exit_dt"], float(raw_logit), float(labels[i]))
                        )
                else:
                    oof_logit_stream.append(raw_logit)
                    oof_label_stream.append(float(labels[i]))
            else:
                platt_a, platt_b, platt_active = 1.0, 0.0, False
                p_win = raw_p_win
            accepted = p_win >= probability_threshold
            oos_rows.append(row)
            if accepted:
                filtered_rows.append(row)
            predictions.append(
                {
                    "symbol": row["symbol"],
                    "side": row["side"],
                    "source": row["source"],
                    "entry_time": row["entry_time"],
                    "regime": row["regime"],
                    "p_win": p_win,
                    "raw_p_win": raw_p_win,
                    "platt_a": platt_a,
                    "platt_b": platt_b,
                    "platt_calibrated": platt_active,
                    "accepted": accepted,
                    "label": row["label"],
                    "pnl": row["pnl"],
                    "fee": row["fee"],
                }
            )

        p_win_dist = _summarize_p_win_distribution(
            predictions, threshold=probability_threshold
        )
        calibration = _summarize_calibration(predictions, method=cal_method)
        feature_weights = _summarize_feature_weights(
            weight_history, FEATURE_NAMES
        )
        threshold_sweep = _build_threshold_sweep(
            oos_rows,
            predictions,
            thresholds=validated_sweep,
            active_threshold=probability_threshold,
        )
        walk_forward = {
            "status": "ok",
            "min_train_trades": min_train_trades,
            "matched_trades": len(matched_rows),
            "oos_trades": len(oos_rows),
            "probability_threshold": probability_threshold,
            "calibrate_probabilities": bool(calibrate_probabilities),
            "purge_open_trades": bool(purge_open_trades),
            "purged_open_trade_refs": int(purged_open_refs_total),
            "missing_exit_time_trades": int(missing_exit_trades),
            "baseline_oos": _summarize_subset(oos_rows),
            "filtered_oos": _summarize_subset(filtered_rows),
            "p_win_distribution": p_win_dist,
            "calibration": calibration,
            "feature_weights": feature_weights,
            "threshold_sweep": threshold_sweep,
            "predictions": predictions,
        }

    advisory_digest = _build_advisory_digest(
        timeframe=timeframe,
        trade_source=trade_source,
        by_regime=by_regime,
        walk_forward=walk_forward,
    )

    candle_summary = {
        sym: int(len(df)) for sym, df in sorted(candles_by_symbol.items())
    }

    return {
        "db_path": db_path,
        "history_files": history_files,
        "timeframe": timeframe,
        "trade_source": trade_source,
        "round_trip_cost_pct": float(round_trip_cost_pct),
        "feature_names": list(FEATURE_NAMES),
        "candle_counts": candle_summary,
        "total_closed_trades": len(trades),
        "journal_trades": journal_count,
        "backtest_trades": backtest_count,
        "matched_trades": len(matched_rows),
        "by_regime": by_regime,
        "walk_forward": walk_forward,
        "advisory_digest": advisory_digest,
    }


def build_meta_labeling_report_from_candles(
    candles_by_symbol: Mapping[str, pd.DataFrame],
    *,
    timeframe: str = "1h",
    round_trip_cost_pct: float = 0.30,
    min_train_trades: int = 20,
    probability_threshold: float = 0.55,
    sweep_thresholds: Sequence[float] = DEFAULT_SWEEP_THRESHOLDS,
    l2_penalty: float = 1.0,
    calibrate_probabilities: bool = True,
    purge_open_trades: bool = True,
    regime_config: RegimeConfig | None = None,
    backtest_initial_capital: float = 10_000.0,
    backtest_fee_pct: float = 0.10,
    backtest_slippage_pct: float = 0.05,
    backtest_stop_loss_atr: float | None = 1.5,
    backtest_take_profit_atr: float | None = 3.0,
    strategy_buy_threshold: float = 0.60,
    strategy_sell_threshold: float = -0.60,
) -> dict[str, Any]:
    """Build a pure in-memory, DB-free causal regime & meta-labeling report."""
    if not math.isfinite(round_trip_cost_pct) or round_trip_cost_pct <= 0.0:
        raise ValueError("round_trip_cost_pct must be finite and > 0")
    if min_train_trades < 2:
        raise ValueError("min_train_trades must be at least 2")
    if not (0.0 < probability_threshold < 1.0):
        raise ValueError("probability_threshold must be in (0, 1)")
    validated_sweep = _validate_sweep_thresholds(sweep_thresholds)

    normalized_candles = _normalize_in_memory_candles(candles_by_symbol)
    sim_trades = _simulate_backtest_trades(
        normalized_candles,
        initial_capital=backtest_initial_capital,
        fee_pct=backtest_fee_pct,
        slippage_pct=backtest_slippage_pct,
        stop_loss_atr=backtest_stop_loss_atr,
        take_profit_atr=backtest_take_profit_atr,
        buy_threshold=strategy_buy_threshold,
        sell_threshold=strategy_sell_threshold,
    )

    return _evaluate_meta_labeling(
        candles_by_symbol=normalized_candles,
        trades=sim_trades,
        journal_count=0,
        backtest_count=len(sim_trades),
        db_path=None,
        history_files=[],
        timeframe=timeframe,
        trade_source="backtest",
        round_trip_cost_pct=round_trip_cost_pct,
        min_train_trades=min_train_trades,
        probability_threshold=probability_threshold,
        validated_sweep=validated_sweep,
        l2_penalty=l2_penalty,
        calibrate_probabilities=calibrate_probabilities,
        regime_config=regime_config,
        purge_open_trades=purge_open_trades,
    )


def build_meta_labeling_report_from_db(
    db_path: str | Path | None = "data/atlas.db",
    *,
    timeframe: str = "5m",
    trade_source: TradeSource = "journal",
    history_files: Sequence[str | Path] | None = None,
    round_trip_cost_pct: float = 0.30,
    min_train_trades: int = 20,
    probability_threshold: float = 0.55,
    sweep_thresholds: Sequence[float] = DEFAULT_SWEEP_THRESHOLDS,
    l2_penalty: float = 1.0,
    calibrate_probabilities: bool = True,
    purge_open_trades: bool = True,
    regime_config: RegimeConfig | None = None,
    backtest_initial_capital: float = 10_000.0,
    backtest_fee_pct: float = 0.10,
    backtest_slippage_pct: float = 0.05,
    backtest_stop_loss_atr: float | None = 1.5,
    backtest_take_profit_atr: float | None = 3.0,
    strategy_buy_threshold: float = 0.60,
    strategy_sell_threshold: float = -0.60,
) -> dict[str, Any]:
    """Build a strictly read-only, causal regime & meta-labeling report."""
    if trade_source not in ("journal", "backtest", "combined"):
        raise ValueError(
            "trade_source must be one of 'journal', 'backtest', or 'combined'"
        )
    if not math.isfinite(round_trip_cost_pct) or round_trip_cost_pct <= 0.0:
        raise ValueError("round_trip_cost_pct must be finite and > 0")
    if min_train_trades < 2:
        raise ValueError("min_train_trades must be at least 2")
    if not (0.0 < probability_threshold < 1.0):
        raise ValueError("probability_threshold must be in (0, 1)")
    validated_sweep = _validate_sweep_thresholds(sweep_thresholds)

    use_history_files = history_files is not None and len(history_files) > 0
    needs_db = (trade_source in ("journal", "combined")) or (not use_history_files)

    path: Path | None = Path(db_path) if db_path is not None else None
    if needs_db:
        if path is None:
            raise ValueError("db_path is required when history_files is not provided or journal is read")
        if not path.exists():
            raise FileNotFoundError(f"Database not found: {path}")

    if use_history_files:
        assert history_files is not None
        candles_by_symbol = _load_candles_from_history_files(history_files)
    else:
        assert path is not None
        candles_by_symbol = _read_candles_by_symbol(path, timeframe=timeframe)

    trades: list[dict[str, Any]] = []
    journal_count = 0
    backtest_count = 0

    if trade_source in ("journal", "combined"):
        assert path is not None
        journal_trades = _read_closed_trades(path)
        journal_count = len(journal_trades)
        trades.extend(journal_trades)

    if trade_source in ("backtest", "combined"):
        sim_trades = _simulate_backtest_trades(
            candles_by_symbol,
            initial_capital=backtest_initial_capital,
            fee_pct=backtest_fee_pct,
            slippage_pct=backtest_slippage_pct,
            stop_loss_atr=backtest_stop_loss_atr,
            take_profit_atr=backtest_take_profit_atr,
            buy_threshold=strategy_buy_threshold,
            sell_threshold=strategy_sell_threshold,
        )
        backtest_count = len(sim_trades)
        trades.extend(sim_trades)

    return _evaluate_meta_labeling(
        candles_by_symbol=candles_by_symbol,
        trades=trades,
        journal_count=journal_count,
        backtest_count=backtest_count,
        db_path=str(path) if path is not None else None,
        history_files=[str(item) for item in history_files] if use_history_files else [],
        timeframe=timeframe,
        trade_source=trade_source,
        round_trip_cost_pct=round_trip_cost_pct,
        min_train_trades=min_train_trades,
        probability_threshold=probability_threshold,
        validated_sweep=validated_sweep,
        l2_penalty=l2_penalty,
        calibrate_probabilities=calibrate_probabilities,
        regime_config=regime_config,
        purge_open_trades=purge_open_trades,
    )


def _fmt_pct(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value) * 100.0:.1f}%"
    return "n/a"


def _fmt_signed_pct(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value) * 100.0:+.1f}%"
    return "n/a"


def _fmt_prob(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.3f}"
    return "n/a"


def _fmt_signed_prob(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):+.3f}"
    return "n/a"


def _fmt_weight(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):+.3f}"
    return "n/a"


def _fmt_money(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.2f}"
    return "n/a"


def format_meta_labeling_markdown(
    payload: dict[str, Any],
    *,
    db_path: str | Path | None = "data/atlas.db",
) -> str:
    hist_files = payload.get("history_files") or []
    if hist_files:
        origin_label = f"History files: `{len(hist_files)}` CSV/JSON file(s)"
    else:
        origin_label = f"Database: `{db_path}` (read-only)"

    candle_counts = payload.get("candle_counts") or {}
    candles_str = (
        ", ".join(f"{sym}={cnt}" for sym, cnt in sorted(candle_counts.items()))
        if candle_counts
        else "none"
    )

    lines = [
        "# ATLAS Offline Regime & Meta-Labeling Report",
        "",
        f"{origin_label} | Timeframe: `{payload.get('timeframe')}` | Source: `{payload.get('trade_source', 'journal')}`",
        "",
        "> Strictly read-only offline research report. No orders are issued "
        "and no source databases or files were modified.",
        "",
        f"- Loaded candles: `{candles_str}`",
        f"- Total candidate trades: **{payload.get('total_closed_trades', 0)}** "
        f"(journal: `{payload.get('journal_trades', 0)}`, backtest: `{payload.get('backtest_trades', 0)}`)",
        f"- Causal regime-matched trades: **{payload.get('matched_trades', 0)}**",
        f"- Purge open trades (anti-leakage): **`{(payload.get('walk_forward') or {}).get('purge_open_trades', True)}`** "
        f"(purged refs: `{(payload.get('walk_forward') or {}).get('purged_open_trade_refs', 0)}`, "
        f"missing exit_time: `{(payload.get('walk_forward') or {}).get('missing_exit_time_trades', 0)}`)",
        "",
        "## Performance by Market Regime",
        "",
        "| Regime | Trades | Win Rate | Total PnL | Total Fee | Avg PnL |",
        "| :--- | ---: | ---: | ---: | ---: | ---: |",
    ]
    by_regime = payload.get("by_regime") or {}
    if by_regime:
        for regime in sorted(by_regime):
            b = by_regime[regime]
            lines.append(
                f"| {regime} | {b['trades']} | {_fmt_pct(b['win_rate'])} | "
                f"{_fmt_money(b['total_pnl'])} | {_fmt_money(b['total_fee'])} | "
                f"{_fmt_money(b['avg_pnl'])} |"
            )
    else:
        lines.append("| (none) | 0 | n/a | 0.00 | 0.00 | n/a |")

    wf = payload.get("walk_forward") or {}
    dist = wf.get("p_win_distribution") or _summarize_p_win_distribution(
        [], threshold=float(wf.get("probability_threshold") or 0.55)
    )
    cal = wf.get("calibration") or _summarize_calibration([])

    lines.extend(
        [
            "",
            "## Walk-Forward Meta-Labeling (Out-of-Sample)",
            "",
            f"- Status: `{wf.get('status')}` (threshold: `{wf.get('probability_threshold')}`, "
            f"calibration: `{cal.get('method', 'platt_oof')}`)",
            "",
            "| Cohort | Trades | Win Rate | Total PnL | Total Fee | Avg PnL |",
            "| :--- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for label, key in (
        ("Baseline (all OOS)", "baseline_oos"),
        ("Filtered (p_win >= threshold)", "filtered_oos"),
    ):
        b = wf.get(key) or _summarize_subset([])
        lines.append(
            f"| {label} | {b['trades']} | {_fmt_pct(b['win_rate'])} | "
            f"{_fmt_money(b['total_pnl'])} | {_fmt_money(b['total_fee'])} | "
            f"{_fmt_money(b['avg_pnl'])} |"
        )

    lines.extend(
        [
            "",
            "### OOS Score (`p_win`) Distribution",
            "",
            "| Count | Min | P25 | Median | Mean | P75 | Max | >= Threshold |",
            "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            f"| {dist['count']} | {_fmt_prob(dist['min'])} | {_fmt_prob(dist['p25'])} | "
            f"{_fmt_prob(dist['median'])} | {_fmt_prob(dist['mean'])} | "
            f"{_fmt_prob(dist['p75'])} | {_fmt_prob(dist['max'])} | {dist['above_threshold']} |",
            "",
            "### OOS Probability Calibration (Brier Score)",
            "",
            "| Method | Brier Score | Raw Brier | Baseline Brier | Skill Score (BSS) | Mean Pred | Observed Win Rate | Calibration Gap | Status |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
            f"| `{cal.get('method', 'platt_oof')}` | {_fmt_prob(cal['brier_score'])} | "
            f"{_fmt_prob(cal.get('raw_brier_score'))} | {_fmt_prob(cal['baseline_brier_score'])} | "
            f"{_fmt_signed_prob(cal['brier_skill_score'])} | {_fmt_prob(cal['mean_predicted_prob'])} | "
            f"{_fmt_pct(cal['observed_win_rate'])} | {_fmt_signed_prob(cal['calibration_gap'])} | "
            f"`{cal['quality']}` |",
        ]
    )

    weights = wf.get("feature_weights") or []
    lines.extend(
        [
            "",
            "### Walk-Forward Feature Weights (Standardized Log-Odds)",
            "",
            "| Feature | Mean Weight | Latest Weight | Mean |Weight| | Positive Steps |",
            "| :--- | ---: | ---: | ---: | ---: |",
        ]
    )
    if weights:
        for fw in weights:
            pos_str = f"{fw['positive_steps']}/{fw['total_steps']}"
            lines.append(
                f"| `{fw['feature']}` | {_fmt_weight(fw['mean_weight'])} | "
                f"{_fmt_weight(fw['latest_weight'])} | {float(fw['mean_abs_weight']):.3f} | "
                f"{pos_str} |"
            )
    else:
        lines.append("| (none) | n/a | n/a | n/a | 0/0 |")

    sweep = wf.get("threshold_sweep") or []
    lines.extend(
        [
            "",
            "### OOS Threshold Sweep",
            "",
            "| Threshold | Edge vs Prior | Trades | Kept % | Win Rate | Total PnL | Total Fee | Fee Saved | Avg PnL |",
            "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    if sweep:
        for row in sweep:
            thr_label = f"**{float(row['threshold']):.2f}**" if row.get("is_active") else f"{float(row['threshold']):.2f}"
            lines.append(
                f"| {thr_label} | {_fmt_signed_pct(row.get('edge_vs_prior'))} | "
                f"{row['trades']} | {_fmt_pct(row['kept_pct'])} | "
                f"{_fmt_pct(row['win_rate'])} | {_fmt_money(row['total_pnl'])} | "
                f"{_fmt_money(row['total_fee'])} | {_fmt_pct(row['fee_reduction_pct'])} | "
                f"{_fmt_money(row['avg_pnl'])} |"
            )
    else:
        lines.append("| n/a | n/a | 0 | n/a | n/a | 0.00 | 0.00 | n/a | n/a |")

    digest = payload.get("advisory_digest") or _build_advisory_digest(
        timeframe=str(payload.get("timeframe") or "5m"),
        trade_source=str(payload.get("trade_source") or "journal"),
        by_regime=by_regime,
        walk_forward=wf,
    )
    lines.extend(
        [
            "",
            "## Read-Only Advisory Digest",
            "",
            f"**Summary:** {digest['headline']}",
            "",
        ]
    )
    for note in digest.get("notes") or []:
        lines.append(f"- {note}")

    lines.append("")
    return "\n".join(lines)


def _parse_sweep_arg(raw: str) -> tuple[float, ...]:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise argparse.ArgumentTypeError("sweep thresholds cannot be empty")
    try:
        values = tuple(float(p) for p in parts)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid threshold list: {raw!r}") from exc
    for v in values:
        if not math.isfinite(v) or not (0.0 < v < 1.0):
            raise argparse.ArgumentTypeError(
                f"each sweep threshold must be in (0, 1), got {v!r}"
            )
    return values


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.meta_labeling",
        description="Read-only offline regime & meta-labeling research audit.",
    )
    parser.add_argument("--db", default="data/atlas.db", help="Path to SQLite DB (read-only).")
    parser.add_argument(
        "--history-files",
        nargs="+",
        default=None,
        help="Optional CSV/JSON OHLCV history files (e.g. BTCUSDT_1h.csv or BTCUSDT=path.csv).",
    )
    parser.add_argument("--timeframe", default="5m", help="Candle timeframe label (default: 5m).")
    parser.add_argument(
        "--source",
        choices=("journal", "backtest", "combined"),
        default=None,
        help="Trade source: journal, backtest, or combined (defaults to backtest when --history-files is given, else journal).",
    )
    parser.add_argument("--cost-pct", type=float, default=0.30, help="Round-trip cost pct (default: 0.30).")
    parser.add_argument("--min-train", type=int, default=20, help="Min trades before OOS scoring.")
    parser.add_argument("--threshold", type=float, default=0.55, help="Filter probability threshold.")
    parser.add_argument(
        "--no-calibrate",
        action="store_true",
        help="Disable causal out-of-sample Platt scaling and use raw logistic probabilities.",
    )
    parser.add_argument(
        "--no-purge",
        action="store_true",
        help="Disable purging of still-open overlapping trades (legacy comparison only; risks look-ahead leakage).",
    )
    parser.add_argument(
        "--sweep-thresholds",
        type=_parse_sweep_arg,
        default=DEFAULT_SWEEP_THRESHOLDS,
        help="Comma-separated probability thresholds for OOS sweep.",
    )
    parser.add_argument("--fee-pct", type=float, default=0.10, help="Backtest one-way fee pct (default: 0.10).")
    parser.add_argument("--slippage-pct", type=float, default=0.05, help="Backtest one-way slippage pct (default: 0.05).")
    parser.add_argument("--stop-loss-atr", type=float, default=1.5, help="Backtest stop-loss ATR multiplier.")
    parser.add_argument("--take-profit-atr", type=float, default=3.0, help="Backtest take-profit ATR multiplier.")
    parser.add_argument("--json", action="store_true", help="Print deterministic JSON.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    effective_source: TradeSource = (
        args.source
        if args.source is not None
        else ("backtest" if args.history_files else "journal")
    )
    payload = build_meta_labeling_report_from_db(
        db_path=args.db,
        timeframe=args.timeframe,
        trade_source=effective_source,
        history_files=args.history_files,
        round_trip_cost_pct=args.cost_pct,
        min_train_trades=args.min_train,
        probability_threshold=args.threshold,
        sweep_thresholds=args.sweep_thresholds,
        calibrate_probabilities=not args.no_calibrate,
        purge_open_trades=not args.no_purge,
        backtest_fee_pct=args.fee_pct,
        backtest_slippage_pct=args.slippage_pct,
        backtest_stop_loss_atr=args.stop_loss_atr,
        backtest_take_profit_atr=args.take_profit_atr,
    )
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(format_meta_labeling_markdown(payload, db_path=args.db), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
