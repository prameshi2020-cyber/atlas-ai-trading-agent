from __future__ import annotations

import ast
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.analysis.daily_trend_atr import (
    DailyTrendATRConfig,
    DailyTrendATRStrategy,
    VolTargetConfig,
    apply_causal_vol_target,
    compute_causal_vol_target_weights,
    compute_hysteresis_bands_and_actions,
    main as cli_main,
    run_daily_trend_report,
    simulate_long_only_spot,
)
from app.analysis.strategy import Signal


def _make_ohlcv(closes: list[float], *, spread: float = 0.5, start: str = "2024-01-01") -> pd.DataFrame:
    ts = pd.date_range(start=start, periods=len(closes), freq="1D", tz="UTC")
    c = np.asarray(closes, dtype=float)
    return pd.DataFrame(
        {
            "timestamp": ts,
            "open": c,
            "high": c + spread,
            "low": np.maximum(0.01, c - spread),
            "close": c,
            "volume": np.full(len(closes), 100.0),
        }
    )


def test_config_rejects_invalid_and_non_long_only_values() -> None:
    with pytest.raises(ValueError):
        DailyTrendATRConfig(sma_window=1)
    with pytest.raises(ValueError):
        DailyTrendATRConfig(sma_window=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        DailyTrendATRConfig(atr_period=0)
    with pytest.raises(ValueError):
        DailyTrendATRConfig(hysteresis_atr_k=-0.1)
    with pytest.raises(ValueError):
        DailyTrendATRConfig(hysteresis_atr_k=float("nan"))
    with pytest.raises(ValueError):
        DailyTrendATRConfig(long_only=False)

    with pytest.raises(ValueError):
        VolTargetConfig(max_weight=1.5)
    with pytest.raises(ValueError):
        VolTargetConfig(min_weight=0.6, max_weight=0.4)
    with pytest.raises(ValueError):
        VolTargetConfig(min_rebalance_delta=-0.01)


def test_hysteresis_holds_state_inside_band_and_emits_transitions_only() -> None:
    # SMA50=100, ATR=1.0, k=1.0 => upper=101.0, lower=99.0
    closes = [100.0] * 50 + [100.5, 102.0, 100.2, 99.5, 98.0, 99.8]
    df = _make_ohlcv(closes, spread=0.5)
    df["atr_14"] = 1.0
    cfg = DailyTrendATRConfig(sma_window=50, atr_period=14, hysteresis_atr_k=1.0)
    table = compute_hysteresis_bands_and_actions(df, cfg)

    # Bar 50: 100.5 inside [99, 101] -> stay CASH (HOLD)
    assert table.iloc[50]["action"] == "HOLD"
    assert int(table.iloc[50]["state"]) == 0
    # Bar 51: 102.0 > upper -> BUY (0 -> 1)
    assert table.iloc[51]["action"] == "BUY"
    assert int(table.iloc[51]["state"]) == 1
    # Bars 52, 53: inside band -> maintain LONG (HOLD)
    assert table.iloc[52]["action"] == "HOLD"
    assert int(table.iloc[52]["state"]) == 1
    assert table.iloc[53]["action"] == "HOLD"
    assert int(table.iloc[53]["state"]) == 1
    # Bar 54: 98.0 < lower -> SELL (1 -> 0)
    assert table.iloc[54]["action"] == "SELL"
    assert int(table.iloc[54]["state"]) == 0
    # Bar 55: back inside band -> stay CASH (HOLD)
    assert table.iloc[55]["action"] == "HOLD"
    assert int(table.iloc[55]["state"]) == 0


def test_strategy_is_stateless_matches_vectorized_table_and_is_causal() -> None:
    rng = np.random.default_rng(7)
    steps = rng.normal(0.1, 1.5, size=140)
    closes = (100.0 + np.cumsum(steps)).clip(min=10.0).tolist()
    df = _make_ohlcv(closes, spread=1.0)
    df["atr_14"] = 2.0
    cfg = DailyTrendATRConfig(sma_window=20, atr_period=14, hysteresis_atr_k=0.5)
    strat = DailyTrendATRStrategy(cfg)
    table = compute_hysteresis_bands_and_actions(df, cfg)

    # Match vectorized actions across every bar after warmup
    for idx in range(25, len(df)):
        sig = strat.generate_signal("BTCUSDT", df.iloc[: idx + 1])
        assert isinstance(sig, Signal)
        assert sig.action == table.iloc[idx]["action"]
        assert math.isfinite(sig.score) and math.isfinite(sig.confidence)
        assert -1.0 <= sig.score <= 1.0
        assert 0.0 <= sig.confidence <= 1.0

    # Strict causality: mutating future bars must not alter signal at cutoff
    cutoff = 85
    df_mut = df.copy()
    df_mut.loc[cutoff + 1 :, ["open", "high", "low", "close"]] *= 5.0
    sig_orig = strat.generate_signal("BTCUSDT", df.iloc[: cutoff + 1])
    sig_mut = strat.generate_signal("BTCUSDT", df_mut.iloc[: cutoff + 1])
    assert sig_orig == sig_mut


def test_fail_closed_on_incomplete_or_invalid_inputs() -> None:
    cfg = DailyTrendATRConfig(sma_window=20, atr_period=14, hysteresis_atr_k=0.5)
    strat = DailyTrendATRStrategy(cfg)

    with pytest.raises(ValueError):
        strat.generate_signal("BTCUSDT", pd.DataFrame())

    short_df = _make_ohlcv([100.0] * 10)
    assert strat.generate_signal("BTCUSDT", short_df).action == "HOLD"

    df_nan = _make_ohlcv([100.0] * 30)
    df_nan["atr_14"] = 1.0
    df_nan.loc[29, "atr_14"] = float("nan")
    assert strat.generate_signal("BTCUSDT", df_nan).action == "HOLD"

    df_neg_atr = _make_ohlcv([100.0] * 30)
    df_neg_atr["atr_14"] = 1.0
    df_neg_atr.loc[29, "atr_14"] = -0.5
    assert strat.generate_signal("BTCUSDT", df_neg_atr).action == "HOLD"

    df_no_atr = pd.DataFrame({"close": [100.0] * 30})
    assert strat.generate_signal("BTCUSDT", df_no_atr).action == "HOLD"


def test_spot_simulator_never_shorts_and_fills_next_bar_open() -> None:
    # Prices jump only on open[11] so we can verify exact next-bar-open fill & zero SHORT exposure
    closes = [100.0] * 15
    df = _make_ohlcv(closes)
    df["open"] = [100.0] * 15
    df.loc[11, "open"] = 110.0  # BUY at actions[10] should fill at 110.0
    df.loc[13, "open"] = 121.0  # SELL at actions[12] should fill at 121.0

    actions = ["HOLD"] * 15
    actions[6] = "SELL"   # SELL while flat must NOT open a SHORT
    actions[10] = "BUY"
    actions[12] = "SELL"
    actions[13] = "SELL"  # duplicate SELL must stay flat

    eq, trades, exposure = simulate_long_only_spot(
        "BTCUSDT",
        df,
        actions,
        start_idx=5,
        fee_pct=0.0,
        slippage_pct=0.0,
    )
    assert len(trades) == 1
    assert math.isclose(trades[0].entry_price, 110.0, rel_tol=1e-9)
    assert math.isclose(trades[0].exit_price, 121.0, rel_tol=1e-9)
    assert math.isclose(trades[0].return_pct, 10.0, rel_tol=1e-9)
    assert math.isclose(float(eq.iloc[-1]), 1.10, rel_tol=1e-9)
    # In market only on bars 11 and 12 out of 10 evaluated bars (5..14)
    assert math.isclose(exposure, 0.2, rel_tol=1e-9)


def test_vol_target_is_causal_unlevered_and_respects_deadband() -> None:
    idx = pd.date_range("2024-01-01", periods=100, freq="1D", tz="UTC")
    rng = np.random.default_rng(123)
    rets = pd.Series(rng.normal(0.0, 0.03, size=100), index=idx)
    cfg = VolTargetConfig(target_ann_vol=0.20, lookback_days=20, min_rebalance_delta=0.05, max_weight=1.0)
    w = compute_causal_vol_target_weights(rets, cfg)

    assert (w >= 0.0).all() and (w <= 1.0).all()
    # Mutating day 60 onward must not change weights on days 0..60 (strict shift(1) causality)
    rets_mut = rets.copy()
    rets_mut.iloc[60:] = 0.25
    w_mut = compute_causal_vol_target_weights(rets_mut, cfg)
    pd.testing.assert_series_equal(w.iloc[:61], w_mut.iloc[:61])

    # Every non-zero weight change must respect min_rebalance_delta
    diffs = w.diff().dropna().abs()
    nonzero = diffs[diffs > 1e-12]
    assert (nonzero >= 0.05 - 1e-12).all()

    eq = (1.0 + rets).cumprod()
    vt_eq, w_out, to_out = apply_causal_vol_target(eq, cfg, fee_pct=0.10, slippage_pct=0.05)
    assert len(vt_eq) == len(eq)
    assert np.isfinite(vt_eq.to_numpy()).all()
    assert (w_out <= 1.0).all()
    # Deadband should produce strictly fewer or equal turnover events than 0% deadband
    cfg_zero = VolTargetConfig(target_ann_vol=0.20, lookback_days=20, min_rebalance_delta=0.0, max_weight=1.0)
    _, _, to_zero = apply_causal_vol_target(eq, cfg_zero, fee_pct=0.10, slippage_pct=0.05)
    assert int((to_out > 0).sum()) <= int((to_zero > 0).sum())


def test_cli_rejects_database_paths_and_emits_strict_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_file = tmp_path / "atlas.db"
    db_file.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="database"):
        cli_main(["--asset", f"BTCUSDT:{db_file}", "--start-idx", "30"])

    csv_a = tmp_path / "BTCUSDT_1d.csv"
    csv_b = tmp_path / "ETHUSDT_1d.csv"
    closes_a = [100.0 + i * 0.4 + math.sin(i / 4.0) * 3.0 for i in range(120)]
    closes_b = [200.0 + i * 0.3 + math.cos(i / 5.0) * 5.0 for i in range(120)]
    _make_ohlcv(closes_a, spread=1.5).to_csv(csv_a, index=False)
    _make_ohlcv(closes_b, spread=2.5).to_csv(csv_b, index=False)

    with pytest.raises(ValueError, match="database"):
        cli_main(["--asset", f"BTCUSDT:{csv_a}", "--start-idx", "55", "--output", str(tmp_path / "out.sqlite")])

    out_json = tmp_path / "report.json"
    rc = cli_main([
        "--asset", f"BTCUSDT:{csv_a}",
        "--asset", f"ETHUSDT:{csv_b}",
        "--start-idx", "55",
        "--min-rebalance-delta", "0.05",
        "--format", "json",
        "--output", str(out_json),
    ])
    assert rc == 0
    payload = json.loads(out_json.read_text(encoding="utf-8"), parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
    assert payload["mode"] == "OFFLINE_ADVISORY_ONLY"
    assert payload["execution_assumptions"]["fill_timing"] == "next_bar_open"
    assert len(payload["assets"]) == 2
    assert capsys.readouterr().out.strip().startswith("{")

    # Direct programmatic report also works without network or DB
    rep = run_daily_trend_report(
        {"BTCUSDT": _make_ohlcv(closes_a, spread=1.5)},
        start_idx=55,
    )
    assert "Offline Advisory Only" in rep.format_markdown()


def test_module_respects_offline_read_only_import_boundary() -> None:
    mod_path = Path(__file__).resolve().parents[1] / "app" / "analysis" / "daily_trend_atr.py"
    tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
    forbidden_prefixes = (
        "app.trading",
        "app.risk",
        "app.strategy",
        "app.database",
        "sqlite3",
        "urllib",
        "requests",
        "httpx",
        "socket",
        "subprocess",
    )
    violations: list[str] = []
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            names = [base] + [f"{base}.{a.name}" if base else a.name for a in node.names]
        elif isinstance(node, ast.Call):
            fn = node.func
            dyn = (isinstance(fn, ast.Name) and fn.id == "__import__") or (
                isinstance(fn, ast.Attribute) and fn.attr == "import_module"
            )
            if dyn and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                names = [node.args[0].value]
        for nm in names:
            if any(nm == p or nm.startswith(p + ".") for p in forbidden_prefixes):
                violations.append(f"{node.lineno}: {nm}")
    assert not violations, f"Forbidden imports in daily_trend_atr.py: {violations}"


def test_spot_simulator_fee_and_slippage_monotonicity() -> None:
    closes = [100.0] * 10 + [120.0] * 10 + [110.0] * 10
    df = _make_ohlcv(closes, spread=0.5)
    actions = ["HOLD"] * len(df)
    actions[6] = "BUY"
    actions[15] = "SELL"

    eq_zero, tr_zero, _ = simulate_long_only_spot(
        "BTCUSDT", df, actions, start_idx=5, fee_pct=0.0, slippage_pct=0.0
    )
    eq_cost, tr_cost, _ = simulate_long_only_spot(
        "BTCUSDT", df, actions, start_idx=5, fee_pct=0.10, slippage_pct=0.05
    )
    assert len(tr_zero) == 1 and len(tr_cost) == 1
    assert tr_cost[0].return_pct < tr_zero[0].return_pct
    assert float(eq_cost.iloc[-1]) < float(eq_zero.iloc[-1])


def test_vol_target_exact_deadband_threshold() -> None:
    idx = pd.date_range("2024-01-01", periods=12, freq="1D", tz="UTC")
    # Constant alternating returns produce deterministic realized vol -> raw_w well below 1.0
    rets = pd.Series([0.02, -0.02] * 6, index=idx)
    cfg = VolTargetConfig(target_ann_vol=0.20, lookback_days=4, min_rebalance_delta=0.05, warmup_weight=1.0)
    w = compute_causal_vol_target_weights(rets, cfg)
    # Bars 0..3 stay at warmup_weight=1.0 (rolling(4) is valid at idx 3, shifted to idx 4)
    assert (w.iloc[:4] == 1.0).all()
    assert float(w.iloc[4]) < 0.95
    # Subsequent bars have identical realized vol so delta=0 < 0.05 -> weight stays locked
    assert (w.iloc[4:] == w.iloc[4]).all()


def test_markdown_formats_large_prices_without_scientific_notation() -> None:
    closes = [59_000.0 + i * 25.0 for i in range(90)]
    rep = run_daily_trend_report({"BTCUSDT": _make_ohlcv(closes, spread=200.0)}, start_idx=55)
    md = rep.format_markdown()
    assert "e+" not in md.lower()
    assert "61,225.00" in md


def test_report_aligns_assets_with_different_start_dates() -> None:
    closes_a = [100.0 + i * 0.5 for i in range(120)]
    closes_b = [200.0 + i * 0.3 for i in range(100)]
    df_a = _make_ohlcv(closes_a, spread=1.0, start="2024-01-01")
    df_b = _make_ohlcv(closes_b, spread=2.0, start="2024-01-21")
    rep = run_daily_trend_report({"BTCUSDT": df_a, "ETHUSDT": df_b}, start_idx=55)
    assert rep.window_start == "2024-03-16"
    assert rep.evaluated_bars == 45
    assert len(rep.assets) == 2


def test_report_computes_trigger_distance_for_cash_and_long_states() -> None:
    # Monotonic uptrend -> LONG state, close well above lower band -> positive buffer
    up_closes = [100.0 + i * 1.0 for i in range(90)]
    # Monotonic downtrend -> CASH state, close below upper band -> positive distance to BUY
    down_closes = [200.0 - i * 1.0 for i in range(90)]
    rep = run_daily_trend_report(
        {
            "LONGASSET": _make_ohlcv(up_closes, spread=1.0),
            "CASHASSET": _make_ohlcv(down_closes, spread=1.0),
        },
        start_idx=55,
    )
    by_sym = {a.symbol: a for a in rep.assets}
    assert by_sym["LONGASSET"].latest_state == "LONG"
    assert by_sym["LONGASSET"].latest_distance_to_trigger_pct is not None
    assert by_sym["LONGASSET"].latest_distance_to_trigger_pct > 0.0

    assert by_sym["CASHASSET"].latest_state == "CASH"
    assert by_sym["CASHASSET"].latest_distance_to_trigger_pct is not None
    assert by_sym["CASHASSET"].latest_distance_to_trigger_pct > 0.0

    md = rep.format_markdown()
    assert "Trigger Dist" in md
    assert "vs SELL" in md
    assert "to BUY" in md
    payload = rep.to_dict()
    assert all("latest_distance_to_trigger_pct" in a for a in payload["assets"])
