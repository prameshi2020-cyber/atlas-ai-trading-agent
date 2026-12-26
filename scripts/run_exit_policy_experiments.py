from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from app.analysis.portfolio_simulator import (
    PortfolioConfig,
    PortfolioSimulator,
    load_feature_frames,
)
from app.market.funding_history import load_funding_history

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "reports" / "research" / "portfolio_simulator_latest.json"
OUT = ROOT / "reports" / "research" / "exit_policy_experiments_latest.json"
MD = ROOT / "reports" / "research" / "exit_policy_experiments_latest.md"


def main() -> None:
    source = json.loads(SOURCE.read_text(encoding="utf-8"))
    symbols = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
    frames, data_quality = load_feature_frames(symbols=symbols, timeframe="1h")
    funding, funding_quality = load_funding_history(
        ROOT / "data" / "derivatives" / "funding_history.sqlite", symbols
    )
    s = source["settings"]
    base = PortfolioConfig(
        initial_capital=s["initial_capital"],
        risk_per_trade=s["risk_per_trade"],
        max_positions=s["max_positions"],
        max_position_pct=s["max_position_pct"],
        max_total_exposure_pct=s["max_total_exposure_pct"],
        daily_loss_limit_pct=s["daily_loss_limit_pct"],
        max_drawdown_pct=s["max_drawdown_pct"],
        fee_pct_per_side=s["fee_pct_per_side"],
        slippage_pct_per_side=s["slippage_pct_per_side"],
        stop_loss_atr=s["stop_loss_atr"],
        take_profit_atr=s["take_profit_atr"],
        regime_aware=s["regime_aware"],
        correlation_aware_sizing=False,
    )
    folds = source["walk_forward"]["folds"]
    # A small predeclared sensitivity set around the current 1.5 ATR / 3 ATR baseline.
    profiles = {
        "baseline_1_5R_stop_3R_target": (1.5, 3.0),
        "tight_stop_1R_target_3R": (1.0, 3.0),
        "wide_stop_2R_target_3R": (2.0, 3.0),
        "shorter_target_1_5R_stop_2_25R_target": (1.5, 2.25),
        "longer_target_1_5R_stop_4_5R_target": (1.5, 4.5),
    }
    variants = {}
    for name, (stop_atr, target_atr) in profiles.items():
        cfg_values = {
            field: getattr(base, field) for field in base.__dataclass_fields__
        }
        cfg_values.update({
            "stop_loss_atr": stop_atr,
            "take_profit_atr": target_atr,
        })
        cfg = PortfolioConfig(**cfg_values)
        sim = PortfolioSimulator(cfg)
        full = sim.run(frames, timeframe="1h", funding_rates=funding)
        fold_results = []
        for fold in folds:
            result = PortfolioSimulator(cfg).run(
                frames,
                timeframe="1h",
                trade_start=fold["oos_start"],
                trade_end=fold["oos_end"],
                funding_rates=funding,
            )
            fold_results.append({
                "fold": fold["fold"],
                "oos_start": fold["oos_start"],
                "oos_end": fold["oos_end"],
                "metrics": result["metrics"],
            })
        returns = [x["metrics"]["total_return_pct"] for x in fold_results]
        drawdowns = [x["metrics"]["max_drawdown_pct"] for x in fold_results]
        variants[name] = {
            "stop_loss_atr": stop_atr,
            "take_profit_atr": target_atr,
            "nominal_reward_risk": round(target_atr / stop_atr, 4),
            "full_sample": full["metrics"],
            "walk_forward": {
                "folds": fold_results,
                "median_oos_return_pct": float(np.median(returns)),
                "median_oos_drawdown_pct": float(np.median(drawdowns)),
                "positive_folds": sum(x > 0 for x in returns),
                "total_oos_trades": sum(x["metrics"]["total_trades"] for x in fold_results),
            },
            "research_only": True,
            "execution_enabled": False,
        }
    baseline = variants["baseline_1_5R_stop_3R_target"]
    comparison = {}
    for name, result in variants.items():
        comparison[name] = {
            "full_return_delta_pp": round(
                result["full_sample"]["total_return_pct"]
                - baseline["full_sample"]["total_return_pct"], 6
            ),
            "median_oos_return_delta_pp": round(
                result["walk_forward"]["median_oos_return_pct"]
                - baseline["walk_forward"]["median_oos_return_pct"], 6
            ),
            "median_oos_drawdown_delta_pp": round(
                result["walk_forward"]["median_oos_drawdown_pct"]
                - baseline["walk_forward"]["median_oos_drawdown_pct"], 6
            ),
            "positive_fold_delta": (
                result["walk_forward"]["positive_folds"]
                - baseline["walk_forward"]["positive_folds"]
            ),
        }
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_report_generated_at": source["generated_at"],
        "status": "HEALTHY",
        "method": (
            "Five predeclared stop/target profiles; same signals, symbols, capital, "
            "risk budget, fees, slippage, funding, and disjoint chronological OOS windows. "
            "Only stop/target ATR multiples differ."
        ),
        "variants": variants,
        "comparison_vs_baseline": comparison,
        "data_quality": data_quality,
        "funding_quality": funding_quality,
        "trading_enabled": False,
        "execution_enabled": False,
        "warning": (
            "This is sensitivity analysis on a short shared sample, not parameter optimization. "
            "Do not select the best-looking profile or change production defaults from these results. "
            "All variants require a longer untouched forward evaluation."
        ),
    }
    OUT.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    lines = [
        "# ATLAS Exit Policy Sensitivity",
        "",
        f"Generated: {payload['generated_at']} | Status: {payload['status']}",
        "",
        "> Research only. No strategy defaults or execution settings were modified.",
        "",
        "## Comparison",
        "",
        "| Profile | Stop / Target ATR | Full return | Full DD | Median OOS return | Median OOS DD | Positive folds | OOS trades |",
        "|:--|--:|--:|--:|--:|--:|--:|--:|",
    ]
    for name, result in variants.items():
        full = result["full_sample"]
        wf = result["walk_forward"]
        lines.append(
            f"| {name} | {result['stop_loss_atr']} / {result['take_profit_atr']} "
            f"| {full['total_return_pct']}% | {full['max_drawdown_pct']}% "
            f"| {wf['median_oos_return_pct']:.4f}% | {wf['median_oos_drawdown_pct']:.4f}% "
            f"| {wf['positive_folds']}/3 | {wf['total_oos_trades']} |"
        )
    for name, result in variants.items():
        lines += ["", f"## {name}", "", "| Fold | Return | Max DD | Trades | Win rate | Profit factor |", "|--:|--:|--:|--:|--:|--:|"]
        for fold in result["walk_forward"]["folds"]:
            m = fold["metrics"]
            lines.append(
                f"| {fold['fold']} | {m['total_return_pct']}% | {m['max_drawdown_pct']}% "
                f"| {m['total_trades']} | {m['win_rate_pct']}% | {m['profit_factor']} |"
            )
    lines += ["", "## Methodology", "", payload["method"], "", payload["warning"], ""]
    MD.write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({
        "status": payload["status"],
        "variants": {
            name: {
                "stop_atr": result["stop_loss_atr"],
                "target_atr": result["take_profit_atr"],
                "full_return_pct": result["full_sample"]["total_return_pct"],
                "full_drawdown_pct": result["full_sample"]["max_drawdown_pct"],
                "median_oos_return_pct": result["walk_forward"]["median_oos_return_pct"],
                "median_oos_drawdown_pct": result["walk_forward"]["median_oos_drawdown_pct"],
                "positive_folds": result["walk_forward"]["positive_folds"],
                "oos_trades": result["walk_forward"]["total_oos_trades"],
            }
            for name, result in variants.items()
        },
        "reports": [str(OUT), str(MD)],
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
