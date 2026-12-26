import pandas as pd
import pytest

from app.analysis.backtest import BacktestEngine
from app.analysis.indicators import REQUIRED_FEATURE_COLUMNS
from app.analysis.regime_backtest import (
    RegimeAwareStrategy,
    classify_candle_regime,
    classify_regime_series,
    run_regime_aware_backtest,
    run_chronological_holdout,
    run_expanding_walk_forward,
)
from app.analysis.strategy import Signal


class AlwaysBuy:
    def generate_signal(self, symbol, features):
        return Signal(symbol, "BUY", 0.8, 0.8, ["test signal"])


class AlwaysSell:
    def generate_signal(self, symbol, features):
        return Signal(symbol, "SELL", -0.8, 0.8, ["test signal"])


def make_features(count=75, trend="up"):
    timestamps = pd.date_range("2026-01-01", periods=count, freq="1h", tz="UTC")
    rows = []
    for i, stamp in enumerate(timestamps):
        close = 100.0 + i if trend == "up" else 100.0 if trend == "flat" else 100.0 - i
        row = {
            "timestamp": stamp, "open": close - 0.1, "high": close + 1.0,
            "low": close - 1.0, "close": close, "volume": 100.0, "atr_14": 1.0,
        }
        for col in REQUIRED_FEATURE_COLUMNS:
            row.setdefault(col, 50.0 if col == "rsi_14" else 0.1)
        rows.append(row)
    return pd.DataFrame(rows)


def test_regime_requires_minimum_history_and_is_causal():
    frame = make_features(75, "up")
    assert classify_candle_regime(frame.iloc[:59]).trend == "UNKNOWN"
    labels = classify_regime_series(frame)
    assert labels[58].trend == "UNKNOWN"
    assert labels[-1].trend == "BULLISH"

    changed_future = frame.copy()
    changed_future.loc[70:, ["open", "high", "low", "close"]] = [1.0, 2.0, 0.5, 1.0]
    assert classify_candle_regime(frame.iloc[:65]) == classify_candle_regime(changed_future.iloc[:65])


def test_regime_gate_blocks_buy_in_range_and_sell_in_bull_market():
    flat = make_features(trend="flat")
    blocked = RegimeAwareStrategy(AlwaysBuy()).generate_signal("TEST", flat)
    assert blocked.action == "HOLD"
    assert any("Blocked by causal regime gate" in reason for reason in blocked.reasons)

    rising = make_features(trend="up")
    blocked_short = RegimeAwareStrategy(AlwaysSell()).generate_signal("TEST", rising)
    assert blocked_short.action == "HOLD"


def test_regime_aware_comparison_runs_identical_cost_model_and_reports_segments():
    frame = make_features(trend="up")
    report = run_regime_aware_backtest(
        "TEST", frame, AlwaysBuy,
        initial_capital=10_000.0, fee_pct=0.10, slippage_pct=0.05,
        stop_loss_atr=None, take_profit_atr=None,
    )
    assert report.baseline["total_trades"] == 1
    assert report.regime_aware["total_trades"] == 1
    assert report.baseline["fees_paid"] == pytest.approx(20.0)
    assert report.baseline["slippage_paid"] > 0.0
    assert report.methodology["costs"]["included_in_trade_pnl"] is True
    assert report.regime_attribution[0]["fees_paid"] == pytest.approx(20.0)
    assert report.regime_attribution[0]["slippage_paid"] > 0.0
    assert report.regime_attribution[0]["regime"] == "BULLISH_NORMAL"
    assert report.regime_attribution[0]["trades"] == 1
    assert report.regime_attribution[0]["sample_sufficient"] is False
    assert report.to_dict()["symbol"] == "TEST"


def test_regime_aware_filter_can_abstain_without_fabricating_trades():
    frame = make_features(trend="flat")
    report = run_regime_aware_backtest(
        "TEST", frame, AlwaysBuy,
        initial_capital=10_000.0, fee_pct=0.0, slippage_pct=0.0,
        stop_loss_atr=None, take_profit_atr=None,
    )
    assert report.baseline["total_trades"] == 1
    assert report.regime_aware["total_trades"] == 0
    assert report.regime_attribution == []


def test_regime_comparison_rejects_duplicate_timestamps():
    frame = make_features()
    frame.loc[1, "timestamp"] = frame.loc[0, "timestamp"]
    with pytest.raises(ValueError, match="unique"):
        run_regime_aware_backtest("TEST", frame, AlwaysBuy)


def test_chronological_holdout_never_opens_before_cutoff():
    frame = make_features(100, "up")
    report = run_chronological_holdout(
        "TEST", frame, AlwaysBuy, train_fraction=0.70,
        initial_capital=10_000.0, fee_pct=0.10, slippage_pct=0.05,
        stop_loss_atr=None, take_profit_atr=None,
    )
    assert report["split_method"] == "chronological"
    assert report["cutoff_timestamp"] == report["holdout_start"]
    assert report["baseline"]["total_trades"] == 1
    assert report["regime_aware"]["total_trades"] == 1
    assert report["research_only"] is True


def test_expanding_walk_forward_uses_disjoint_chronological_oos_folds():
    frame = make_features(180, "up")
    report = run_expanding_walk_forward(
        "TEST", frame, AlwaysBuy, folds=3, initial_train_fraction=0.50,
        warmup_bars=120, initial_capital=10_000.0, fee_pct=0.10,
        slippage_pct=0.05, stop_loss_atr=None, take_profit_atr=None,
    )
    folds = report["fold_results"]
    assert report["mode"] == "expanding_chronological_oos"
    assert report["folds"] == 3
    assert report["test_intervals_disjoint"] is True
    assert report["parameter_fitting"] is False
    assert [item["oos_start"] for item in folds] == [
        frame.iloc[90]["timestamp"].isoformat(),
        frame.iloc[120]["timestamp"].isoformat(),
        frame.iloc[150]["timestamp"].isoformat(),
    ]
    assert [item["oos_bars"] for item in folds] == [30, 30, 30]
    assert all(item["regime_aware"]["total_trades"] >= 0 for item in folds)


def test_expanding_walk_forward_rejects_too_many_folds_and_duplicate_times():
    frame = make_features(100, "up")
    with pytest.raises(ValueError, match="folds"):
        run_expanding_walk_forward("TEST", frame, AlwaysBuy, folds=6)
    frame.loc[1, "timestamp"] = frame.loc[0, "timestamp"]
    with pytest.raises(ValueError, match="unique"):
        run_expanding_walk_forward("TEST", frame, AlwaysBuy)
