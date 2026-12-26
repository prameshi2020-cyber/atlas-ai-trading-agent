from datetime import datetime, timezone, timedelta

from app.analysis.bootstrap_validation import build_validation_report, holm_adjust


def _events(symbol="BTCUSDT", side="BUY", net=0.5):
    rows = []
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for fold in range(5):
        start = base + timedelta(days=fold * 3)
        end = start + timedelta(hours=47)
        for k in range(4):
            decision = start + timedelta(hours=k * 13)
            index = fold * 100 + k * 13
            rows.append({
                "symbol": symbol, "side": side, "regime": "BULLISH",
                "net_return_pct": net, "decision_index": index,
                "exit_index": index + 12, "oos_fold": fold,
                "fold_start": start.isoformat(), "fold_end": end.isoformat(),
                "decision_at": decision.isoformat(),
            })
    return rows


def test_holm_adjustment_is_monotonic_and_preserves_input_order():
    assert holm_adjust([0.01, 0.04, 0.03]) == [0.03, 0.06, 0.06]


def test_block_bootstrap_report_has_ci_holm_and_fold_stability():
    events = _events() + _events("ETHUSDT", "SELL", -0.4)
    report = build_validation_report(
        {(12, "raw"): events, (12, "regime_gated"): events},
        horizons=(12,), block_hours=24, reps=100, seed=7,
    )
    assert len(report["comparisons"]) == 4
    positive = next(x for x in report["comparisons"] if x["symbol"] == "BTCUSDT")
    negative = next(x for x in report["comparisons"] if x["symbol"] == "ETHUSDT")
    assert positive["ci95_low_pct"] == 0.5
    assert positive["ci95_high_pct"] == 0.5
    assert positive["positive_folds"] == 5
    assert positive["p_positive_holm"] >= positive["p_positive_raw"]
    assert negative["mean_net_return_pct"] == -0.4
    assert report["bootstrap_replicates"] == 100
