from pathlib import Path
p=Path("app/analysis/bootstrap_validation.py")
s=p.read_text(encoding="utf-8")
marker="\ndef build_validation_report("
if "def build_block_length_sensitivity(" not in s:
    fn = '''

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
                block_seed += (int(block_hours) - 168) * 10000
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
'''
    s=s.replace(marker, fn+marker)
needle='''    adjusted = holm_adjust([x["p_positive_raw"] for x in comparisons])
    for row, p_adj in zip(comparisons, adjusted):
        row["p_positive_holm"] = round(float(p_adj), 6)
    return {
'''
replace='''    adjusted = holm_adjust([x["p_positive_raw"] for x in comparisons])
    for row, p_adj in zip(comparisons, adjusted):
        row["p_positive_holm"] = round(float(p_adj), 6)
    sensitivity_horizon = 12 if 12 in horizons else max(horizons)
    block_length_sensitivity = build_block_length_sensitivity(
        events_by_key, horizon=sensitivity_horizon, variants=variants,
        block_lengths=BLOCK_HOURS, reps=reps, seed=seed,
    )
    return {
'''
if needle not in s: raise SystemExit("bootstrap integration anchor not found")
s=s.replace(needle,replace)
needle2='''        "descriptive_regime_splits": descriptive_regimes,
        "fold_stability":'''
replace2='''        "descriptive_regime_splits": descriptive_regimes,
        "block_length_sensitivity": block_length_sensitivity,
        "fold_stability":'''
if needle2 not in s: raise SystemExit("bootstrap return anchor not found")
s=s.replace(needle2,replace2)
p.write_text(s,encoding="utf-8")

p=Path("app/analysis/signal_forward_returns.py")
s=p.read_text(encoding="utf-8")
needle='''        for row in validation["descriptive_regime_splits"]:
            lines.append(f"| {row['horizon_hours']}h | {row['variant']} | {row['regime']} | {row['events_non_overlapping']} | {row['mean_net_return_pct']:.4f}% | [{row['ci95_low_pct']:.4f}%, {row['ci95_high_pct']:.4f}%] |")
'''
replace=needle+'''        sensitivity = validation.get("block_length_sensitivity", {})
        if sensitivity:
            lines += ["", "### Block-length sensitivity (robustness only)", "",
              f"Selected horizon: {sensitivity['horizon_hours']}h. The primary confirmatory analysis remains {sensitivity['primary_block_hours']}h; alternate lengths are robustness checks only and are not added to the Holm family.",
              "", "| Block hours | Variant | Symbol | Side | N | Mean net | 95% CI |",
              "|--:|:--|:--|:--|--:|--:|:--|"]
            for row in sensitivity["checks"]:
                lines.append(f"| {row['block_hours']} | {row['variant']} | {row['symbol']} | {row['side']} | {row['events_non_overlapping']} | {row['mean_net_return_pct']:.4f}% | [{row['ci95_low_pct']:.4f}%, {row['ci95_high_pct']:.4f}%] |")
'''
if "### Block-length sensitivity (robustness only)" not in s:
    if needle not in s: raise SystemExit("markdown insertion anchor not found")
    s=s.replace(needle,replace)
p.write_text(s,encoding="utf-8")

p=Path("docs/SIGNAL_FORWARD_RETURN_RESEARCH.md")
with p.open("a",encoding="utf-8") as f:
    f.write("""

## Bootstrap block-length robustness check

The primary inferential analysis continues to use synchronized 168-hour (seven-day) circular moving blocks. A separate robustness-only analysis recomputes 12-hour OOS subgroup confidence intervals using 24-, 72-, and 168-hour blocks for raw and regime-gated variants. This check is descriptive: it does not add tests to, or change, the predeclared 48-comparison Holm family. Event-weighted intervals are not portfolio-return intervals. Any subgroup whose interval changes sign across block lengths should be treated as sensitive to dependence assumptions rather than as evidence of a tradable edge.
""")
