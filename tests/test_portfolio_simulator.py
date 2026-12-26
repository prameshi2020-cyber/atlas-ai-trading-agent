from types import SimpleNamespace
import numpy as np
import pandas as pd
import pytest

from app.analysis.portfolio_simulator import PortfolioConfig, PortfolioSimulator, run_walk_forward


class FixedStrategy:
    def __init__(self, actions=None):
        self.actions = actions or {}
    def generate_signal(self, symbol, features):
        stamp = pd.Timestamp(features.iloc[-1]["timestamp"])
        action = self.actions.get((symbol, stamp), "BUY")
        return SimpleNamespace(action=action, confidence=0.9)


def make_frames(symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"), n=80, gaps=None, wide_bar=None):
    stamps = pd.date_range("2026-01-01", periods=n, freq="h", tz="UTC")
    frames = {}
    for symbol in symbols:
        rows = []
        for i, stamp in enumerate(stamps):
            if gaps and symbol in gaps and i in gaps[symbol]:
                continue
            high, low = 100.5, 99.5
            if wide_bar and symbol == wide_bar[0] and i == wide_bar[1]:
                high, low = 104.0, 96.0
            rows.append({"timestamp": stamp, "open": 100.0, "high": high, "low": low,
                         "close": 100.0, "atr_14": 1.0, "ema_9": 101.0, "ema_21": 100.0,
                         "macd_histogram": 1.0, "rsi_14": 60.0, "price_vs_ema21": 1.0,
                         "price_vs_sma50": 1.0, "momentum_10": 1.0, "momentum_20": 1.0})
        frames[symbol] = pd.DataFrame(rows)
    return frames


def build_sim(**kwargs):
    config = PortfolioConfig(regime_aware=False, **kwargs)
    sim = PortfolioSimulator(config)
    sim.strategy = FixedStrategy()
    return sim


def test_three_concurrent_positions_fit_under_total_exposure_cap():
    result = build_sim().run(make_frames())
    assert result["metrics"]["total_trades"] == 3
    assert result["max_observed_exposure_pct"] <= 100.0
    assert result["metrics"]["fees_paid"] > 0
    assert result["trading_enabled"] is False
    assert result["execution_enabled"] is False


def test_position_count_and_exposure_caps_are_enforced():
    result = build_sim(max_positions=2, max_position_pct=0.30,
                       max_total_exposure_pct=0.50).run(make_frames())
    assert result["metrics"]["total_trades"] == 2
    assert result["max_observed_exposure_pct"] <= 50.0
    assert result["skipped_entries"]["position_limit"] > 0 or result["skipped_entries"]["exposure_limit"] > 0


def test_entry_uses_next_open_after_prior_closed_candle():
    frames = make_frames(n=70)
    result = build_sim().run(frames)
    first = min(pd.Timestamp(t["entry_time"]) for t in result["trades"])
    assert first == pd.Timestamp("2026-01-01T01:00:00Z")


def test_entry_bar_stop_has_priority_when_stop_and_target_both_touched():
    result = build_sim().run(make_frames(n=70, wide_bar=("BTCUSDT", 1)))
    btc = [t for t in result["trades"] if t["symbol"] == "BTCUSDT"]
    assert btc
    assert btc[0]["exit_reason"] == "ENTRY_BAR_STOP"


def test_only_synchronized_timestamps_are_simulated():
    frames = make_frames(n=80, gaps={"ETHUSDT": {10, 11}})
    result = build_sim().run(frames)
    assert result["data"]["synchronized_bars"] == 78


def test_walk_forward_uses_disjoint_oos_intervals():
    frames = make_frames(n=90)
    result = run_walk_forward(frames, config=PortfolioConfig(regime_aware=False), folds=3)
    spans = [(pd.Timestamp(x["oos_start"]), pd.Timestamp(x["oos_end"])) for x in result["folds"]]
    assert len(spans) == 3
    assert spans[0][1] < spans[1][0] < spans[2][0]
    assert result["method"].startswith("disjoint chronological")
    assert all(10 <= fold["metrics"]["bars"] <= 20 for fold in result["folds"])


def test_config_rejects_exposure_inconsistent_with_position_cap():
    with pytest.raises(ValueError):
        PortfolioConfig(max_position_pct=0.8, max_total_exposure_pct=0.5).validate()


def test_invalid_ohlc_is_rejected():
    frames = make_frames(n=70)
    frames["BTCUSDT"].loc[10, "high"] = 90
    with pytest.raises(ValueError):
        build_sim().run(frames)


def test_stress_suite_includes_low_liquidity_and_correlated_shock():
    from app.analysis.portfolio_simulator import run_stress_scenarios
    result = run_stress_scenarios(make_frames(n=80), base=PortfolioConfig(regime_aware=False))
    assert "low_liquidity" in result
    assert "correlated_4pct_gap_shock" in result
    assert result["correlated_4pct_gap_shock"]["bars"] > 0
    assert result["correlated_4pct_gap_shock"]["total_return_pct"] != result["baseline"]["total_return_pct"]


def test_long_position_pays_positive_funding_and_net_pnl_includes_it():
    frames = make_frames(n=80)
    rates = {"BTCUSDT": [(pd.Timestamp("2026-01-01T03:00:00Z"), 0.0001)]}
    result = build_sim().run(frames, funding_rates=rates)
    btc = next(t for t in result["trades"] if t["symbol"] == "BTCUSDT")
    assert btc["funding_paid"] > 0
    assert btc["net_pnl"] == pytest.approx(btc["gross_pnl"] - btc["fees"] - btc["funding_paid"])
    assert result["funding"]["events_applied"] == 1
    assert result["metrics"]["funding_net_paid_usd"] == pytest.approx(btc["funding_paid"])


def test_short_position_receives_positive_funding_and_pre_entry_event_is_ignored():
    frames = make_frames(n=80)
    sim = build_sim()
    class ShortOnly:
        def generate_signal(self, symbol, features):
            return SimpleNamespace(action="SELL" if symbol == "BTCUSDT" else "HOLD", confidence=0.9)
    sim.strategy = ShortOnly()
    rates = {"BTCUSDT": [(pd.Timestamp("2026-01-01T00:00:00Z"), 0.0001)]}
    result = sim.run(frames, funding_rates=rates)
    btc = next(t for t in result["trades"] if t["symbol"] == "BTCUSDT")
    assert btc["funding_paid"] == 0
    rates["BTCUSDT"].append((pd.Timestamp("2026-01-01T03:00:00Z"), 0.0001))
    result = sim.run(frames, funding_rates=rates)
    btc = next(t for t in result["trades"] if t["symbol"] == "BTCUSDT")
    assert btc["funding_paid"] < 0


def test_funding_events_between_candles_use_prior_open_without_lookahead():
    frames = make_frames(n=80)
    frames["BTCUSDT"].loc[3, "open"] = 200.0
    frames["BTCUSDT"].loc[3, "high"] = 200.5
    frames["BTCUSDT"].loc[3, "low"] = 199.5
    frames["BTCUSDT"].loc[3, "close"] = 200.0
    rates = {"BTCUSDT": [(pd.Timestamp("2026-01-01T02:30:00Z"), 0.0001)]}
    result = build_sim().run(frames, funding_rates=rates)
    btc = next(t for t in result["trades"] if t["symbol"] == "BTCUSDT")
    expected = btc["quantity"] * 100.0 * 0.0001
    assert btc["funding_paid"] == pytest.approx(expected)


def test_config_rejects_leverage_and_non_integer_position_count():
    with pytest.raises(ValueError):
        PortfolioConfig(max_total_exposure_pct=1.5).validate()
    with pytest.raises(ValueError):
        PortfolioConfig(max_positions=2.5).validate()


def test_correlation_aware_sizing_reduces_later_correlated_entry_size():
    frames = make_frames(n=100)
    prices = 100.0 * np.exp(np.cumsum(0.001 + 0.01 * np.sin(np.arange(100) * 0.37)))
    for frame in frames.values():
        frame["close"] = prices
        frame["open"] = prices
        frame["high"] = prices + 0.2
        frame["low"] = prices - 0.2

    class StaggeredStrategy:
        def generate_signal(self, symbol, features):
            last = pd.Timestamp(features.iloc[-1]["timestamp"])
            if symbol == "BTCUSDT":
                action = "BUY"
            elif symbol == "ETHUSDT" and last >= pd.Timestamp("2026-01-03T22:00:00Z"):
                action = "BUY"
            else:
                action = "HOLD"
            return SimpleNamespace(action=action, confidence=0.9)

    baseline = build_sim()
    adjusted = build_sim(correlation_aware_sizing=True, correlation_lookback=30)
    baseline.strategy = StaggeredStrategy()
    adjusted.strategy = StaggeredStrategy()
    plain = baseline.run(frames)
    corr = adjusted.run(frames)
    eth_plain = next(t for t in plain["trades"] if t["symbol"] == "ETHUSDT")
    eth_corr = next(t for t in corr["trades"] if t["symbol"] == "ETHUSDT")
    assert corr["correlation_sizing"]["adjusted_entries"] >= 1
    assert corr["correlation_sizing"]["maximum_absolute_pair_correlation"] > 0.99
    assert eth_corr["entry_notional"] < eth_plain["entry_notional"]
    assert corr["execution_enabled"] is False
    assert corr["trading_enabled"] is False


def test_correlation_sizing_insufficient_history_fails_open_without_adjustment():
    frames = make_frames(n=80)
    class EarlySecondSignal:
        def generate_signal(self, symbol, features):
            if symbol == "BTCUSDT":
                action = "BUY"
            elif symbol == "ETHUSDT" and len(features) >= 5:
                action = "BUY"
            else:
                action = "HOLD"
            return SimpleNamespace(action=action, confidence=0.9)
    sim = build_sim(correlation_aware_sizing=True, correlation_lookback=30)
    sim.strategy = EarlySecondSignal()
    result = sim.run(frames)
    assert result["correlation_sizing"]["insufficient_history_entries"] >= 1
    assert result["correlation_sizing"]["adjusted_entries"] == 0


def test_correlation_lookback_must_be_at_least_ten():
    with pytest.raises(ValueError):
        PortfolioConfig(correlation_aware_sizing=True, correlation_lookback=5).validate()
