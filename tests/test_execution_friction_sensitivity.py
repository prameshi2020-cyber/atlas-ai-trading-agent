import pandas as pd

from app.analysis.execution_friction_sensitivity import (
    _metrics,
    _non_overlapping,
    _price_event,
    render_markdown,
)


def candles():
    return pd.DataFrame({
        "open": [100.0, 101.0, 102.0, 103.0],
        "close": [100.5, 102.0, 104.0, 101.0],
    })


def test_buy_pricing_applies_adverse_slippage_and_two_sided_fees():
    result = _price_event(candles(), 1, 2, "BUY", fee_pct=0.1, slippage_pct=0.05)
    assert result is not None
    assert result["entry_price"] == 101.0
    assert result["exit_price"] == 104.0
    assert result["gross_return_pct"] > result["net_return_pct"]


def test_sell_pricing_is_positive_when_market_falls():
    result = _price_event(candles(), 2, 3, "SELL", fee_pct=0.0, slippage_pct=0.0)
    assert result is not None
    assert result["gross_return_pct"] > 0
    assert result["net_return_pct"] == result["gross_return_pct"]


def test_same_candle_open_to_close_is_valid_and_impossible_timing_is_excluded():
    same_bar = _price_event(candles(), 2, 2, "BUY", 0.1, 0.05)
    assert same_bar is not None
    assert same_bar["entry_index"] == same_bar["exit_index"] == 2
    assert _price_event(candles(), 3, 2, "BUY", 0.1, 0.05) is None
    assert _price_event(candles(), 1, 9, "BUY", 0.1, 0.05) is None


def test_equal_entry_exit_index_is_valid_for_same_candle_open_to_close():
    candles_df = candles()
    result = _price_event(candles_df, 1, 1, "BUY", fee_pct=0.1, slippage_pct=0.05)
    assert result is not None
    assert result["entry_index"] == result["exit_index"] == 1


def test_non_overlap_is_selected_per_symbol_and_side():
    events = [
        {"symbol": "BTC", "side": "BUY", "decision_index": 1, "exit_index": 5, "net_return_pct": 1.0},
        {"symbol": "BTC", "side": "BUY", "decision_index": 3, "exit_index": 7, "net_return_pct": 2.0},
        {"symbol": "BTC", "side": "BUY", "decision_index": 6, "exit_index": 8, "net_return_pct": -1.0},
        {"symbol": "BTC", "side": "SELL", "decision_index": 3, "exit_index": 4, "net_return_pct": 0.5},
    ]
    selected = _non_overlapping(events)
    assert {(x["side"], x["decision_index"]) for x in selected} == {
        ("BUY", 1), ("BUY", 6), ("SELL", 3)
    }


def test_metrics_empty_and_nonempty():
    assert _metrics([])["events"] == 0
    result = _metrics([
        {"net_return_pct": 1.0},
        {"net_return_pct": -0.5},
    ])
    assert result["events"] == 2
    assert result["mean_net_return_pct"] == 0.25
    assert result["profit_factor"] == 2.0


def test_markdown_includes_delay_bootstrap_and_fold_stability():
    report = {
        "generated_at": "2026-12-24T00:00:00+00:00",
        "status": "HEALTHY",
        "scenarios": [],
        "delay_bootstrap_method": "test bootstrap method",
        "delay_bootstrap": [{
            "horizon_hours": 3, "variant": "raw",
            "entry_delay_bars": 1, "exit_delay_bars": 1,
            "non_overlapping": {"events": 10, "mean_net_return_pct": -0.2},
            "ci95_low_pct": -0.4, "ci95_high_pct": -0.1,
            "positive_folds": 0, "folds_with_events": 5,
        }],
        "warnings": [],
    }
    markdown = render_markdown(report)
    assert "Entry/exit delay: bootstrap intervals and fold stability" in markdown
    assert "test bootstrap method" in markdown
    assert "[-0.4000%, -0.1000%]" in markdown
    assert "0/5" in markdown


def test_strategy_signal_is_identical_for_full_prefix_and_single_current_row():
    from app.analysis.strategy import StrategyEngine

    frame = pd.DataFrame([{
        "ema_9": 105.0, "ema_21": 103.0, "macd_histogram": 0.4,
        "rsi_14": 58.0, "price_vs_ema21": 1.2, "price_vs_sma50": 2.1,
        "momentum_10": 0.8, "momentum_20": 1.4,
    }, {
        "ema_9": 101.0, "ema_21": 102.0, "macd_histogram": -0.2,
        "rsi_14": 44.0, "price_vs_ema21": -0.7, "price_vs_sma50": -1.1,
        "momentum_10": -0.3, "momentum_20": -0.6,
    }])
    engine = StrategyEngine()
    full = engine.generate_signal("BTCUSDT", frame)
    current = engine.generate_signal("BTCUSDT", frame.iloc[1:2])
    assert (full.action, full.score, full.confidence, full.reasons) == (
        current.action, current.score, current.confidence, current.reasons
    )


def test_markdown_and_warnings_document_same_candle_hold_and_proxy_limits():
    report = {
        "generated_at": "2026-12-24T00:00:00+00:00",
        "status": "HEALTHY",
        "scenarios": [],
        "delay_bootstrap": [],
        "warnings": [
            "OHLCV open/close prices are proxies, not actual fills; this analysis does not model bid/ask spread, order-book depth, queue priority, market impact, intrabar path, or venue-specific execution.",
            "Exit is anchored to decision_index + horizon + exit_delay, so delayed entry shortens the effective holding period (effective_hold_bars = horizon + exit_delay - entry_delay); same-candle open-to-close holds (exit_index == entry_index) are included, and only impossible cases where exit precedes entry (exit_index < entry_index) are excluded.",
            "Funding history is incomplete for the full-year OHLCV sample (capped at ~179 days) and is not included.",
        ],
    }
    md = render_markdown(report)
    assert "Same-candle open-to-close holds (`exit_index == entry_index`" in md
    assert "shortens the effective holding interval" in md
    assert "order-book depth" in md
    assert "queue priority" in md
    assert "venue-specific execution" in md
    assert "Funding history is incomplete" in md
