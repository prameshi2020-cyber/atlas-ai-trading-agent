import pandas as pd

from app.analysis.signal_forward_returns import _returns, _rolling_summary, _summarize, _trend


def test_directional_gross_returns_are_symmetric():
    candles = pd.DataFrame([{"open": 100.0, "close": 100.0}, {"open": 100.0, "close": 110.0}])
    assert abs(_returns(candles, 0, 1, "BUY", 0, 0)["gross_return_pct"] - 10.0) < 1e-9
    assert abs(_returns(candles, 0, 1, "SELL", 0, 0)["gross_return_pct"] + 10.0) < 1e-9
    candles.loc[1, "close"] = 90.0
    assert abs(_returns(candles, 0, 1, "SELL", 0, 0)["gross_return_pct"] - 10.0) < 1e-9


def test_fees_and_slippage_reduce_returns():
    candles = pd.DataFrame([{"open": 100.0, "close": 100.0}, {"open": 100.0, "close": 110.0}])
    for side in ("BUY", "SELL"):
        free = _returns(candles, 0, 1, side, 0, 0)["net_return_pct"]
        cost = _returns(candles, 0, 1, side, 0.1, 0.05)["net_return_pct"]
        assert cost < free


def test_regime_uses_only_rows_through_decision_index():
    frame = pd.DataFrame([{"close": 100.0 + i} for i in range(70)])
    before = _trend(frame, 65)
    frame.loc[66:, "close"] = 1.0
    assert _trend(frame, 65) == before


def test_non_overlapping_selection_is_per_symbol_and_side():
    events = [
        {"symbol":"BTCUSDT","side":"BUY","decision_index":10,"exit_index":13,"net_return_pct":1.0,"gross_return_pct":1.2},
        {"symbol":"BTCUSDT","side":"BUY","decision_index":12,"exit_index":15,"net_return_pct":-1.0,"gross_return_pct":-.8},
        {"symbol":"BTCUSDT","side":"BUY","decision_index":14,"exit_index":17,"net_return_pct":1.0,"gross_return_pct":1.2},
        {"symbol":"BTCUSDT","side":"SELL","decision_index":12,"exit_index":15,"net_return_pct":1.0,"gross_return_pct":1.2},
    ]
    summary = _summarize(events)
    assert summary["all_events"]["events"] == 4
    assert summary["non_overlapping_events"]["events"] == 3

def test_rolling_summary_keeps_folds_separate_and_reports_sides():
    events = [
        {"oos_fold":0,"fold_start":"a","fold_end":"b","symbol":"BTCUSDT","side":"BUY","decision_index":1,"exit_index":2,"net_return_pct":1.0,"gross_return_pct":1.2},
        {"oos_fold":0,"fold_start":"a","fold_end":"b","symbol":"ETHUSDT","side":"SELL","decision_index":1,"exit_index":2,"net_return_pct":-0.5,"gross_return_pct":-0.3},
        {"oos_fold":1,"fold_start":"c","fold_end":"d","symbol":"BTCUSDT","side":"SELL","decision_index":3,"exit_index":4,"net_return_pct":0.5,"gross_return_pct":0.7},
    ]
    summary = _rolling_summary(events, folds=2)
    assert [f["all_events"]["events"] for f in summary["folds"]] == [2, 1]
    assert summary["folds"][0]["by_side"]["BUY"]["mean_net_return_pct"] == 1.0
    assert summary["folds"][0]["non_overlapping_events"]["events"] == 2
    assert summary["aggregate_oos"]["events"] == 3
    assert summary["aggregate_non_overlapping_oos"]["events"] == 3
    assert summary["by_symbol_side"]["BTCUSDT | BUY"]["all_events"]["events"] == 1
    assert summary["folds"][0]["by_symbol_side"]["BTCUSDT | BUY"]["all_events"]["events"] == 1


def test_group_summaries_preserve_symbol_side_and_regime_intersections():
    from app.analysis.signal_forward_returns import _group_summaries
    events = [
        {"symbol":"BTCUSDT","side":"BUY","regime":"BULLISH","decision_index":1,"exit_index":2,"net_return_pct":0.4,"gross_return_pct":0.6},
        {"symbol":"BTCUSDT","side":"BUY","regime":"BEARISH","decision_index":3,"exit_index":4,"net_return_pct":-0.2,"gross_return_pct":0.0},
    ]
    groups = _group_summaries(events,"symbol","regime")
    assert groups["BTCUSDT | BULLISH"]["all_events"]["events"] == 1
    assert groups["BTCUSDT | BEARISH"]["all_events"]["mean_net_return_pct"] == -0.2
