"""Time-block bootstrap diagnostics for the read-only forward-return event study."""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime
import numpy as np

BLOCK_HOURS = (24, 72, 168)
BOOTSTRAP_REPS = 1000
BOOTSTRAP_SEED = 20261224


def holm_adjust(p_values):
    """Holm step-down adjusted p-values, preserving input order."""
    p = [min(1.0, max(0.0, float(x))) for x in p_values]
    order = sorted(range(len(p)), key=lambda i: p[i])
    adjusted = [0.0] * len(p)
    running = 0.0
    m = len(p)
    for rank, idx in enumerate(order):
        running = max(running, (m - rank) * p[idx])
        adjusted[idx] = min(1.0, running)
    return adjusted


def _dt(value):
    return datetime.fromisoformat(value)


def _non_overlapping(events):
    groups = defaultdict(list)
    for event in events:
        groups[(event["oos_fold"], event["symbol"], event["side"])].append(event)
    selected = []
    for rows in groups.values():
        last_exit = -1
        for event in sorted(rows, key=lambda x: x["decision_index"]):
            if event["decision_index"] > last_exit:
                selected.append(event)
                last_exit = event["exit_index"]
    return selected


def _fold_layout(events):
    layout = {}
    for event in events:
        fold = event["oos_fold"]
        if fold not in layout:
            start, end = _dt(event["fold_start"]), _dt(event["fold_end"])
            hours = int((end - start).total_seconds() // 3600) + 1
            layout[fold] = (start, max(1, hours))
    return layout


def _bootstrap_group_means(events, group_key, reps, block_hours, seed):
    """Synchronized circular moving-block bootstrap across symbols within each OOS fold."""
    if not events:
        return {}
    selected = _non_overlapping(events)
    if not selected:
        return {}
    layout = _fold_layout(selected)
    labels = sorted({group_key(e) for e in selected})
    label_index = {label: i for i, label in enumerate(labels)}
    n_groups = len(labels)
    values = np.asarray([float(e["net_return_pct"]) for e in selected], dtype=float)
    group_ids = np.asarray([label_index[group_key(e)] for e in selected], dtype=int)
    fold_ids = np.asarray([int(e["oos_fold"]) for e in selected], dtype=int)
    offsets = np.asarray([
        int((_dt(e["decision_at"]) - layout[e["oos_fold"]][0]).total_seconds() // 3600)
        for e in selected
    ], dtype=int)
    fold_hours = {fold: hours for fold, (_, hours) in layout.items()}
    for i, fold in enumerate(fold_ids):
        offsets[i] = min(max(0, offsets[i]), fold_hours[int(fold)] - 1)

    observed_sum = np.bincount(group_ids, weights=values, minlength=n_groups)
    observed_count = np.bincount(group_ids, minlength=n_groups)
    observed = observed_sum / np.maximum(observed_count, 1)
    rng = np.random.default_rng(seed)
    event_weights = np.zeros((reps, len(selected)), dtype=np.float32)
    hour_sequence = np.arange(block_hours)
    for fold, hours in fold_hours.items():
        n_blocks = max(1, math.ceil(hours / block_hours))
        starts = rng.integers(0, hours, size=(reps, n_blocks))
        rep_ids = np.repeat(np.arange(reps), n_blocks * block_hours)
        hour_ids = ((starts[:, :, None] + hour_sequence) % hours).reshape(-1)
        weight_matrix = np.zeros((reps, hours), dtype=np.int16)
        np.add.at(weight_matrix, (rep_ids, hour_ids), 1)
        indices = np.flatnonzero(fold_ids == fold)
        event_weights[:, indices] = weight_matrix[:, offsets[indices]]
    one_hot = np.eye(n_groups, dtype=np.float32)[group_ids]
    weighted_values = event_weights * values[None, :]
    sums = weighted_values @ one_hot
    counts = event_weights @ one_hot
    draws = np.divide(sums, counts, out=np.full((reps, n_groups), np.nan), where=counts > 0)

    result = {}
    for label, idx in label_index.items():
        sample = draws[:, idx]
        sample = sample[np.isfinite(sample)]
        centered = sample - observed[idx]
        p_positive = (int(np.sum(centered >= observed[idx])) + 1) / (len(sample) + 1)
        result[label] = {
            "events_non_overlapping": int(observed_count[idx]),
            "mean_net_return_pct": round(float(observed[idx]), 6),
            "ci95_low_pct": round(float(np.quantile(sample, 0.025)), 6),
            "ci95_high_pct": round(float(np.quantile(sample, 0.975)), 6),
            "p_positive_raw": round(float(p_positive), 6),
            "bootstrap_valid_replicates": int(len(sample)),
        }
    return result



def build_block_length_sensitivity(events_by_key, horizon=12, variants=("raw", "regime_gated"),
                                   block_lengths=BLOCK_HOURS, reps=BOOTSTRAP_REPS,
                                   seed=BOOTSTRAP_SEED):
    """Robustness-only CIs for the selected horizon across predeclared block lengths.

    This does not create additional confirmatory tests or alter the primary 168h family.
    """
    checks = []
    for variant in variants:
        events = list(events_by_key.get((horizon, variant), ()))
        variant_offset = 0 if variant == "raw" else 1
        for block_hours in block_lengths:
            block_seed = seed + int(horizon) * 100 + variant_offset
            if int(block_hours) != 168:
                block_seed = seed + int(horizon) * 100 + variant_offset + int(block_hours) * 10000
            grouped = _bootstrap_group_means(
                events, lambda e: f'{e["symbol"]} | {e["side"]}',
                reps, int(block_hours), block_seed,
            )
            for label, result in grouped.items():
                symbol, side = label.split(" | ", 1)
                checks.append({
                    "horizon_hours": int(horizon), "variant": variant,
                    "block_hours": int(block_hours), "symbol": symbol, "side": side,
                    **result,
                })
    return {
        "purpose": "Robustness-only comparison of event-weighted percentile CIs; not part of the confirmatory hypothesis family.",
        "primary_block_hours": 168,
        "tested_block_hours": [int(x) for x in block_lengths],
        "horizon_hours": int(horizon),
        "checks": checks,
    }

def build_validation_report(events_by_key, horizons, variants=("raw", "regime_gated"),
                            block_hours=168, reps=BOOTSTRAP_REPS, seed=BOOTSTRAP_SEED):
    """Build 7-day block-bootstrap CIs and Holm-corrected positive-edge tests.

    Confirmatory family: all symbol × side × horizon × variant comparisons.
    Regime splits are descriptive only and excluded from the confirmatory family.
    """
    comparisons = []
    descriptive_regimes = []
    fold_stability = []
    for h in horizons:
        for variant in variants:
            events = list(events_by_key.get((h, variant), ()))
            group_results = _bootstrap_group_means(
                events, lambda e: f'{e["symbol"]} | {e["side"]}',
                reps, block_hours, seed + int(h) * 100 + (0 if variant == "raw" else 1),
            )
            for label, result in group_results.items():
                symbol, side = label.split(" | ", 1)
                # Five-fold sign consistency uses fold-local non-overlapping means.
                fold_means = []
                for fold in range(ROLLING_FOLDS_LOCAL):
                    rows = [e for e in events if e.get("oos_fold") == fold]
                    rows = _non_overlapping(rows)
                    rows = [e for e in rows if e["symbol"] == symbol and e["side"] == side]
                    if rows:
                        fold_means.append(float(np.mean([e["net_return_pct"] for e in rows])))
                comparisons.append({
                    "horizon_hours": int(h), "variant": variant, "symbol": symbol, "side": side,
                    **result, "positive_folds": sum(x > 0 for x in fold_means),
                    "folds_with_events": len(fold_means),
                })
            regime_results = _bootstrap_group_means(
                events, lambda e: e["regime"], reps, block_hours,
                seed + int(h) * 100 + (2 if variant == "raw" else 3),
            )
            for regime, result in regime_results.items():
                descriptive_regimes.append({
                    "horizon_hours": int(h), "variant": variant, "regime": regime, **result,
                })

    adjusted = holm_adjust([x["p_positive_raw"] for x in comparisons])
    for row, p_adj in zip(comparisons, adjusted):
        row["p_positive_holm"] = round(float(p_adj), 6)
    sensitivity_horizon = 12 if 12 in horizons else max(horizons)
    block_length_sensitivity = build_block_length_sensitivity(
        events_by_key, horizon=sensitivity_horizon, variants=variants,
        block_lengths=BLOCK_HOURS, reps=reps, seed=seed,
    )
    return {
        "method": "synchronized circular moving-block bootstrap of hourly event timestamps within each chronological OOS fold; non-overlapping event selection is applied per symbol and side before resampling",
        "block_hours": int(block_hours), "bootstrap_replicates": int(reps), "seed": int(seed),
        "confidence_interval": "percentile 95% interval; event-weighted mean net return",
        "hypothesis_family": "all symbol × side × horizon × variant comparisons; one-sided positive-edge p-values adjusted by Holm",
        "comparisons": comparisons,
        "descriptive_regime_splits": descriptive_regimes,
        "block_length_sensitivity": block_length_sensitivity,
        "fold_stability": "positive_folds counts the number of the five chronological OOS folds with a positive non-overlapping subgroup mean",
    }


ROLLING_FOLDS_LOCAL = 5
