"""
Quantitative Research Lab, Monte Carlo Stress Tester & Interactive HTML
Dashboard Generator for ATLAS.

Architecture guarantees:
- Strictly read-only on trading & market databases: reads candles via
  ``load_candles`` and NEVER writes to ``data/atlas.db`` or imports
  ``app.trading``, ``app.risk``, or ``app.strategy``.
- Deterministic & reproducible: Monte Carlo bootstrap uses an isolated
  ``random.Random(seed)`` generator and never mutates global RNG state.
- Zero external frontend dependencies: renders pure inline SVG equity curves,
  underwater drawdown curves, friction sensitivity charts, and risk tables
  into a self-contained dark-mode HTML report.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import html
import json
import math
from pathlib import Path
import random
from typing import Any
import webbrowser

import pandas as pd

from app.analysis.backtest import BacktestEngine, BacktestResult
from app.analysis.indicators import calculate_indicators, drop_warmup_rows
from app.analysis.regime import RegimeSnapshot, classify_regime
from app.analysis.resampler import ResampleResult, resample_ohlcv
from app.analysis.research import BacktestConfig, ResearchCandidate
from app.analysis.research_gate import (
    DataQualityConfig,
    ResearchGateOutcome,
    candles_to_frame,
    validate_ohlcv_frame,
)
from app.analysis.strategy_library import (
    build_default_candidate_suite,
    research_strategy_factories,
    run_strategy_tournament,
)
from app.analysis.walk_forward import WalkForwardConfig
from app.database.models import load_candles

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REPORTS_DIR = PROJECT_ROOT / "reports"

_CHART_PALETTE: tuple[str, ...] = (
    "#38bdf8",  # sky
    "#34d399",  # emerald
    "#f59e0b",  # amber
    "#a78bfa",  # violet
    "#fb7185",  # rose
    "#2dd4bf",  # teal
    "#f97316",  # orange
    "#e879f9",  # fuchsia
)


def _finite_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    num = float(value)
    return num if math.isfinite(num) else default


def _percentile(sorted_values: Sequence[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return float(sorted_values[lo])
    weight = rank - lo
    return float(sorted_values[lo] * (1.0 - weight) + sorted_values[hi] * weight)


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FrictionScenario:
    name: str
    label: str
    fee_pct: float
    slippage_pct: float

    @property
    def round_trip_cost_pct(self) -> float:
        return 2.0 * (self.fee_pct + self.slippage_pct)


DEFAULT_FRICTION_SCENARIOS: tuple[FrictionScenario, ...] = (
    FrictionScenario(name="gross", label="Gross (0.00% RT)", fee_pct=0.0, slippage_pct=0.0),
    FrictionScenario(name="maker", label="Maker (0.08% RT)", fee_pct=0.02, slippage_pct=0.02),
    FrictionScenario(name="taker", label="Default Taker (0.30% RT)", fee_pct=0.10, slippage_pct=0.05),
)


@dataclass(frozen=True, slots=True)
class MonteCarloSummary:
    candidate_id: str
    simulations: int
    seed: int
    trade_count: int
    p05_return_pct: float
    median_return_pct: float
    p95_return_pct: float
    median_max_drawdown_pct: float
    p95_max_drawdown_pct: float
    p99_max_drawdown_pct: float
    prob_loss_pct: float
    prob_dd_over_10_pct: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "simulations": self.simulations,
            "seed": self.seed,
            "trade_count": self.trade_count,
            "p05_return_pct": round(self.p05_return_pct, 4),
            "median_return_pct": round(self.median_return_pct, 4),
            "p95_return_pct": round(self.p95_return_pct, 4),
            "median_max_drawdown_pct": round(self.median_max_drawdown_pct, 4),
            "p95_max_drawdown_pct": round(self.p95_max_drawdown_pct, 4),
            "p99_max_drawdown_pct": round(self.p99_max_drawdown_pct, 4),
            "prob_loss_pct": round(self.prob_loss_pct, 2),
            "prob_dd_over_10_pct": round(self.prob_dd_over_10_pct, 2),
        }


@dataclass(frozen=True, slots=True)
class FrictionCandidateAudit:
    candidate_id: str
    strategy_id: str
    trade_count: int
    gross_return_pct: float
    maker_return_pct: float
    taker_return_pct: float
    cost_drag_pct: float
    has_gross_alpha: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "strategy_id": self.strategy_id,
            "trade_count": self.trade_count,
            "gross_return_pct": round(self.gross_return_pct, 4),
            "maker_return_pct": round(self.maker_return_pct, 4),
            "taker_return_pct": round(self.taker_return_pct, 4),
            "cost_drag_pct": round(self.cost_drag_pct, 4),
            "has_gross_alpha": self.has_gross_alpha,
        }


@dataclass(frozen=True, slots=True)
class EquityCurveSeries:
    candidate_id: str
    equity_points: tuple[float, ...]
    drawdown_points: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class QuantLabReport:
    generated_at: datetime
    symbol: str
    timeframe: str
    tournament: ResearchGateOutcome
    friction_audits: tuple[FrictionCandidateAudit, ...]
    monte_carlo: tuple[MonteCarloSummary, ...]
    curves: tuple[EquityCurveSeries, ...]
    regime: RegimeSnapshot | None = None
    resample_meta: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at.isoformat(),
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "regime": self.regime.to_dict() if self.regime is not None else None,
            "resample_meta": dict(self.resample_meta) if self.resample_meta is not None else None,
            "tournament": self.tournament.to_dict(),
            "friction_audits": [item.to_dict() for item in self.friction_audits],
            "monte_carlo": [item.to_dict() for item in self.monte_carlo],
        }


# ---------------------------------------------------------------------------
# Core quantitative computations (pure, deterministic)
# ---------------------------------------------------------------------------


def build_equity_and_drawdown(result: BacktestResult) -> EquityCurveSeries:
    """Reconstruct realized trade-by-trade equity and positive-magnitude drawdown curves."""
    equity = float(result.initial_capital)
    peak = equity
    eq_points: list[float] = [equity]
    dd_points: list[float] = [0.0]

    for trade in result.trades:
        equity += float(trade.pnl_amount)
        if equity > peak:
            peak = equity
        dd = ((peak - equity) / peak) * 100.0 if peak > 0.0 else 0.0
        eq_points.append(equity)
        dd_points.append(max(0.0, dd))

    return EquityCurveSeries(
        candidate_id=result.symbol,
        equity_points=tuple(eq_points),
        drawdown_points=tuple(dd_points),
    )


def run_monte_carlo_bootstrap(
    candidate_id: str,
    result: BacktestResult,
    *,
    simulations: int = 1_000,
    seed: int = 42,
) -> MonteCarloSummary:
    """
    Deterministic bootstrap resampling over realized trade fractional returns.

    Measures sequence-of-returns risk (worst-case drawdown tails and loss
    probability) without assuming normal return distributions.
    """
    if isinstance(simulations, bool) or not isinstance(simulations, int) or simulations < 1:
        raise ValueError("simulations must be an integer >= 1")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer")

    trade_returns = [
        float(trade.pnl_pct) / 100.0
        for trade in result.trades
        if math.isfinite(float(trade.pnl_pct))
    ]
    n_trades = len(trade_returns)
    if n_trades == 0:
        return MonteCarloSummary(
            candidate_id=candidate_id,
            simulations=0,
            seed=seed,
            trade_count=0,
            p05_return_pct=0.0,
            median_return_pct=0.0,
            p95_return_pct=0.0,
            median_max_drawdown_pct=0.0,
            p95_max_drawdown_pct=0.0,
            p99_max_drawdown_pct=0.0,
            prob_loss_pct=0.0,
            prob_dd_over_10_pct=0.0,
        )

    rng = random.Random(seed)
    initial_capital = float(result.initial_capital)
    final_returns: list[float] = []
    max_drawdowns: list[float] = []
    losses = 0
    dd_over_10 = 0

    for _ in range(simulations):
        equity = initial_capital
        peak = initial_capital
        worst_dd = 0.0

        for _ in range(n_trades):
            r = trade_returns[rng.randrange(n_trades)]
            equity = max(0.0, equity * (1.0 + r))
            if equity > peak:
                peak = equity
            if peak > 0.0:
                dd = ((peak - equity) / peak) * 100.0
                if dd > worst_dd:
                    worst_dd = dd

        ret_pct = ((equity - initial_capital) / initial_capital) * 100.0
        final_returns.append(ret_pct)
        max_drawdowns.append(worst_dd)
        if ret_pct < 0.0:
            losses += 1
        if worst_dd >= 10.0:
            dd_over_10 += 1

    final_returns.sort()
    max_drawdowns.sort()

    return MonteCarloSummary(
        candidate_id=candidate_id,
        simulations=simulations,
        seed=seed,
        trade_count=n_trades,
        p05_return_pct=_percentile(final_returns, 5.0),
        median_return_pct=_percentile(final_returns, 50.0),
        p95_return_pct=_percentile(final_returns, 95.0),
        median_max_drawdown_pct=_percentile(max_drawdowns, 50.0),
        p95_max_drawdown_pct=_percentile(max_drawdowns, 95.0),
        p99_max_drawdown_pct=_percentile(max_drawdowns, 99.0),
        prob_loss_pct=(losses / simulations) * 100.0,
        prob_dd_over_10_pct=(dd_over_10 / simulations) * 100.0,
    )


def run_friction_sensitivity(
    *,
    symbol: str,
    featured: pd.DataFrame,
    candidates: Sequence[ResearchCandidate],
) -> tuple[FrictionCandidateAudit, ...]:
    """Compare each candidate's gross alpha vs maker and default taker execution costs."""
    factories = research_strategy_factories()
    audits: list[FrictionCandidateAudit] = []

    for cand in candidates:
        factory = factories.get(cand.strategy_id)
        if factory is None:
            continue

        scenario_returns: dict[str, float] = {}
        trade_count = 0

        for scenario in DEFAULT_FRICTION_SCENARIOS:
            strategy = factory(cand.parameter_map)
            bt_cfg = BacktestConfig(
                initial_capital=cand.backtest.initial_capital,
                fee_pct=scenario.fee_pct,
                slippage_pct=scenario.slippage_pct,
                stop_loss_atr=cand.backtest.stop_loss_atr,
                take_profit_atr=cand.backtest.take_profit_atr,
            )
            engine = BacktestEngine(strategy=strategy, **bt_cfg.engine_kwargs())
            bt_res = engine.run(symbol=symbol, features=featured)
            scenario_returns[scenario.name] = float(bt_res.total_return_pct)
            if scenario.name == "taker":
                trade_count = int(bt_res.total_trades)

        gross_ret = scenario_returns.get("gross", 0.0)
        maker_ret = scenario_returns.get("maker", 0.0)
        taker_ret = scenario_returns.get("taker", 0.0)
        drag = gross_ret - taker_ret

        audits.append(
            FrictionCandidateAudit(
                candidate_id=cand.candidate_id,
                strategy_id=cand.strategy_id,
                trade_count=trade_count,
                gross_return_pct=gross_ret,
                maker_return_pct=maker_ret,
                taker_return_pct=taker_ret,
                cost_drag_pct=drag,
                has_gross_alpha=gross_ret > 0.0 and trade_count > 0,
            )
        )

    return tuple(audits)


def prepare_frame_with_optional_resample(
    *,
    symbol: str,
    timeframe: str,
    raw_frame: pd.DataFrame | None = None,
    resample_to: str | None = None,
) -> tuple[pd.DataFrame, str, dict[str, Any] | None]:
    """
    Load raw OHLCV candles from ``raw_frame`` or read-only SQLite, and optionally
    resample causally onto ``resample_to`` without mutating caller inputs.
    """
    if raw_frame is None:
        candles = load_candles(symbol=symbol, timeframe=timeframe)
        base_frame = candles_to_frame(candles)
    else:
        base_frame = raw_frame.copy()

    if resample_to is None:
        return base_frame, timeframe.strip(), None

    target_tf = resample_to.strip()
    source_tf = timeframe.strip()
    res: ResampleResult = resample_ohlcv(
        base_frame,
        source_timeframe=source_tf,
        target_timeframe=target_tf,
        require_complete_buckets=True,
    )
    meta = {
        "source_timeframe": res.source_timeframe,
        "target_timeframe": res.target_timeframe,
        "input_rows": res.input_rows,
        "output_rows": res.output_rows,
        "dropped_incomplete_buckets": res.dropped_incomplete_buckets,
    }
    return res.frame, target_tf, meta


def build_quant_lab_report(
    *,
    symbol: str,
    timeframe: str = "1m",
    resample_to: str | None = None,
    raw_frame: pd.DataFrame | None = None,
    candidates: Sequence[ResearchCandidate] | None = None,
    quality_config: DataQualityConfig | None = None,
    walk_forward_config: WalkForwardConfig | None = None,
    mc_simulations: int = 1_000,
    mc_seed: int = 42,
    evaluation_time: datetime | None = None,
) -> QuantLabReport:
    """Run the full read-only quant lab: optional resample + regime + tournament + friction + MC."""
    now = evaluation_time or datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("evaluation_time must be a timezone-aware datetime")

    target_symbol = symbol.strip().upper()
    cand_suite = tuple(candidates) if candidates is not None else build_default_candidate_suite()

    working_frame, effective_tf, resample_meta = prepare_frame_with_optional_resample(
        symbol=target_symbol,
        timeframe=timeframe,
        raw_frame=raw_frame,
        resample_to=resample_to,
    )

    tournament = run_strategy_tournament(
        symbol=target_symbol,
        timeframe=effective_tf,
        raw_frame=working_frame,
        candidates=cand_suite,
        quality_config=quality_config,
        walk_forward_config=walk_forward_config,
        evaluation_time=now,
    )

    friction_audits: tuple[FrictionCandidateAudit, ...] = ()
    mc_summaries: list[MonteCarloSummary] = []
    curves: list[EquityCurveSeries] = []
    regime_snapshot: RegimeSnapshot | None = None

    if tournament.batch_result is not None:
        cleaned, quality = validate_ohlcv_frame(
            working_frame,
            symbol=target_symbol,
            timeframe=effective_tf,
            config=quality_config,
        )
        if quality.passed:
            featured = drop_warmup_rows(calculate_indicators(cleaned))
            if len(featured) >= 3:
                try:
                    regime_snapshot = classify_regime(featured)
                except ValueError:
                    regime_snapshot = None
                friction_audits = run_friction_sensitivity(
                    symbol=target_symbol,
                    featured=featured,
                    candidates=cand_suite,
                )

        for idx, res in enumerate(tournament.batch_result.results):
            eq_series = build_equity_and_drawdown(res.backtest_result)
            curves.append(
                EquityCurveSeries(
                    candidate_id=res.candidate_id,
                    equity_points=eq_series.equity_points,
                    drawdown_points=eq_series.drawdown_points,
                )
            )
            mc_summaries.append(
                run_monte_carlo_bootstrap(
                    res.candidate_id,
                    res.backtest_result,
                    simulations=mc_simulations,
                    seed=mc_seed + idx,
                )
            )

    return QuantLabReport(
        generated_at=now,
        symbol=target_symbol,
        timeframe=effective_tf,
        tournament=tournament,
        friction_audits=friction_audits,
        monte_carlo=tuple(mc_summaries),
        curves=tuple(curves),
        regime=regime_snapshot,
        resample_meta=resample_meta,
    )


# ---------------------------------------------------------------------------
# Pure inline-SVG charting & HTML report renderer
# ---------------------------------------------------------------------------


def _render_svg_lines(
    *,
    title: str,
    series_list: Sequence[tuple[str, Sequence[float]]],
    y_suffix: str = "",
    invert_y_axis: bool = False,
    width: int = 860,
    height: int = 270,
) -> str:
    pad_l, pad_r, pad_t, pad_b = 68, 24, 34, 42
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    normalized: list[tuple[str, list[float]]] = []
    all_vals: list[float] = []
    for label, pts in series_list:
        clean = [float(v) for v in pts if math.isfinite(float(v))]
        if not clean:
            continue
        if len(clean) == 1:
            clean = [clean[0], clean[0]]
        normalized.append((label, clean))
        all_vals.extend(clean)

    if not normalized or not all_vals:
        return (
            f'<svg viewBox="0 0 {width} {height}" class="chart">'
            f'<text x="50%" y="50%" fill="#94a3b8" text-anchor="middle">'
            f'No series data available for {html.escape(title)}</text></svg>'
        )

    y_min = min(all_vals)
    y_max = max(all_vals)
    if abs(y_max - y_min) < 1e-9:
        y_min -= 1.0
        y_max += 1.0
    else:
        margin = (y_max - y_min) * 0.08
        y_min -= margin
        y_max += margin

    def map_y(val: float) -> float:
        ratio = (val - y_min) / (y_max - y_min)
        if invert_y_axis:
            return pad_t + ratio * plot_h
        return pad_t + (1.0 - ratio) * plot_h

    svg_parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" class="chart" role="img" aria-label="{html.escape(title)}">',
        f'<text x="{pad_l}" y="20" fill="#e2e8f0" font-size="13" font-weight="600">{html.escape(title)}</text>',
    ]

    for step in range(5):
        val = y_min + (y_max - y_min) * (step / 4.0)
        y = map_y(val)
        svg_parts.append(
            f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width - pad_r}" y2="{y:.1f}" '
            f'stroke="#1e293b" stroke-width="1" />'
        )
        svg_parts.append(
            f'<text x="{pad_l - 8}" y="{y + 4:.1f}" fill="#94a3b8" font-size="11" '
            f'text-anchor="end">{val:,.2f}{html.escape(y_suffix)}</text>'
        )

    legend_items: list[str] = []
    for idx, (label, pts) in enumerate(normalized):
        color = _CHART_PALETTE[idx % len(_CHART_PALETTE)]
        n_pts = len(pts)
        coords = []
        for i, val in enumerate(pts):
            x = pad_l + (i / max(n_pts - 1, 1)) * plot_w
            y = map_y(val)
            coords.append(f"{x:.1f},{y:.1f}")
        svg_parts.append(
            f'<polyline fill="none" stroke="{color}" stroke-width="2.2" '
            f'stroke-linejoin="round" points="{" ".join(coords)}" />'
        )
        legend_items.append(
            f'<span class="legend-item"><span class="swatch" style="background:{color}"></span>'
            f'{html.escape(label)}</span>'
        )

    svg_parts.append("</svg>")
    legend_html = '<div class="legend">' + "".join(legend_items) + "</div>"
    return "\n".join(svg_parts) + "\n" + legend_html


def render_html_dashboard(report: QuantLabReport) -> str:
    """Render a self-contained dark-mode HTML dashboard for ``QuantLabReport``."""
    dq = report.tournament.data_quality
    dec = report.tournament.deployment_decision
    batch = report.tournament.batch_result

    status_label = "APPROVED" if report.tournament.approved else (dec.verdict if dec else "DATA_BLOCKED")
    status_class = "badge-ok" if report.tournament.approved else ("badge-warn" if status_label == "HOLD" else "badge-bad")

    leaderboard_rows: list[str] = []
    if batch is not None:
        for rank, entry in enumerate(batch.ranked_candidates, start=1):
            m = entry.metrics_used
            pf_raw = m.get("profit_factor", 0.0)
            pf_str = "∞" if (isinstance(pf_raw, float) and math.isinf(pf_raw)) else f"{_finite_float(pf_raw):.2f}"
            ret_val = _finite_float(m.get("total_return_pct"))
            ret_cls = "pos" if ret_val > 0 else ("neg" if ret_val < 0 else "")
            leaderboard_rows.append(
                "<tr>"
                f"<td>{rank}</td>"
                f"<td><code>{html.escape(entry.candidate_id)}</code></td>"
                f"<td class='num'>{entry.score:.2f}</td>"
                f"<td class='num {ret_cls}'>{ret_val:+.2f}%</td>"
                f"<td class='num'>{_finite_float(m.get('max_drawdown_pct')):.2f}%</td>"
                f"<td class='num'>{int(m.get('total_trades', 0))}</td>"
                f"<td class='num'>{_finite_float(m.get('win_rate_pct')):.1f}%</td>"
                f"<td class='num'>{pf_str}</td>"
                f"<td><span class='pill {'pill-ok' if entry.evaluation_decision == 'PASS' else 'pill-bad'}'>{html.escape(entry.evaluation_decision)}</span></td>"
                f"<td><span class='pill {'pill-ok' if entry.robustness_decision == 'PASS' else 'pill-bad'}'>{html.escape(entry.robustness_decision)}</span></td>"
                f"<td>{'YES' if entry.accepted else 'NO'}</td>"
                "</tr>"
            )

    friction_rows: list[str] = []
    for fa in report.friction_audits:
        g_cls = "pos" if fa.gross_return_pct > 0 else "neg"
        m_cls = "pos" if fa.maker_return_pct > 0 else "neg"
        t_cls = "pos" if fa.taker_return_pct > 0 else "neg"
        alpha_badge = (
            "<span class='pill pill-ok'>GROSS ALPHA</span>"
            if fa.has_gross_alpha
            else "<span class='pill pill-bad'>NO GROSS ALPHA</span>"
        )
        friction_rows.append(
            "<tr>"
            f"<td><code>{html.escape(fa.candidate_id)}</code></td>"
            f"<td class='num'>{fa.trade_count}</td>"
            f"<td class='num {g_cls}'>{fa.gross_return_pct:+.2f}%</td>"
            f"<td class='num {m_cls}'>{fa.maker_return_pct:+.2f}%</td>"
            f"<td class='num {t_cls}'>{fa.taker_return_pct:+.2f}%</td>"
            f"<td class='num neg'>-{fa.cost_drag_pct:.2f}%</td>"
            f"<td>{alpha_badge}</td>"
            "</tr>"
        )

    mc_rows: list[str] = []
    for mc in report.monte_carlo:
        mc_rows.append(
            "<tr>"
            f"<td><code>{html.escape(mc.candidate_id)}</code></td>"
            f"<td class='num'>{mc.simulations}</td>"
            f"<td class='num'>{mc.trade_count}</td>"
            f"<td class='num'>{mc.p05_return_pct:+.2f}%</td>"
            f"<td class='num'>{mc.median_return_pct:+.2f}%</td>"
            f"<td class='num'>{mc.p95_return_pct:+.2f}%</td>"
            f"<td class='num'>{mc.p95_max_drawdown_pct:.2f}%</td>"
            f"<td class='num neg'>{mc.p99_max_drawdown_pct:.2f}%</td>"
            f"<td class='num'>{mc.prob_loss_pct:.1f}%</td>"
            "</tr>"
        )

    reasons_items: list[str] = []
    for issue in dq.issues:
        reasons_items.append(f"<li>[Data Quality] {html.escape(issue)}</li>")
    if dec is not None:
        for reason in dec.reasons:
            reasons_items.append(f"<li>[Decision Gate] {html.escape(reason)}</li>")
    reasons_html = (
        "<ul>" + "".join(reasons_items) + "</ul>"
        if reasons_items
        else "<p class='pos'>All data quality and deployment policy checks passed.</p>"
    )

    eq_svg = _render_svg_lines(
        title="Realized Equity Curves (Trade-by-Trade, Default Taker Costs)",
        series_list=[(c.candidate_id, c.equity_points) for c in report.curves],
        y_suffix="",
    )
    dd_svg = _render_svg_lines(
        title="Underwater Drawdown Curves (Positive Magnitude %)",
        series_list=[(c.candidate_id, c.drawdown_points) for c in report.curves],
        y_suffix="%",
        invert_y_axis=True,
    )

    gross_winners = sum(1 for fa in report.friction_audits if fa.has_gross_alpha)
    best_score = (
        f"{batch.ranked_candidates[0].score:.2f} ({batch.ranked_candidates[0].candidate_id})"
        if batch is not None and batch.ranked_candidates
        else "n/a"
    )
    regime_label = (
        f"{report.regime.regime} ({report.regime.trend_direction})"
        if report.regime is not None
        else "n/a"
    )
    resample_note = (
        f" | Resampled {report.resample_meta['source_timeframe']} -> {report.resample_meta['target_timeframe']} "
        f"(bars: {report.resample_meta['output_rows']}, dropped: {report.resample_meta['dropped_incomplete_buckets']})"
        if report.resample_meta is not None
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>ATLAS Quant Lab Report — {html.escape(report.symbol)} ({html.escape(report.timeframe)})</title>
<style>
  :root {{
    --bg: #0b1120; --panel: #111827; --border: #1f2937;
    --text: #e2e8f0; --muted: #94a3b8;
    --ok: #10b981; --warn: #f59e0b; --bad: #ef4444; --accent: #38bdf8;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 28px; background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    line-height: 1.5;
  }}
  .container {{ max-width: 1180px; margin: 0 auto; }}
  header {{
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    border-bottom: 1px solid var(--border); padding-bottom: 16px; margin-bottom: 24px;
  }}
  h1 {{ margin: 0; font-size: 22px; letter-spacing: 0.3px; }}
  .sub {{ color: var(--muted); font-size: 13px; margin-top: 4px; }}
  .badge {{ padding: 6px 14px; border-radius: 999px; font-weight: 700; font-size: 13px; }}
  .badge-ok {{ background: rgba(16,185,129,.18); color: var(--ok); border: 1px solid var(--ok); }}
  .badge-warn {{ background: rgba(245,158,11,.18); color: var(--warn); border: 1px solid var(--warn); }}
  .badge-bad {{ background: rgba(239,68,68,.18); color: var(--bad); border: 1px solid var(--bad); }}
  .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 14px; margin-bottom: 22px; }}
  .card {{ background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 16px; }}
  .kpi-label {{ color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .5px; }}
  .kpi-val {{ font-size: 20px; font-weight: 700; margin-top: 6px; }}
  h2 {{ font-size: 16px; margin: 0 0 12px 0; color: var(--accent); }}
  section {{ margin-bottom: 22px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ padding: 9px 10px; border-bottom: 1px solid var(--border); text-align: left; }}
  th {{ color: var(--muted); font-weight: 600; font-size: 12px; text-transform: uppercase; }}
  td.num, th.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  code {{ background: #1e293b; padding: 2px 6px; border-radius: 4px; font-size: 12px; }}
  .pos {{ color: var(--ok); font-weight: 600; }}
  .neg {{ color: var(--bad); font-weight: 600; }}
  .pill {{ padding: 2px 8px; border-radius: 4px; font-size: 11px; font-weight: 700; }}
  .pill-ok {{ background: rgba(16,185,129,.16); color: var(--ok); }}
  .pill-bad {{ background: rgba(239,68,68,.16); color: var(--bad); }}
  .chart {{ width: 100%; height: auto; display: block; }}
  .legend {{ display: flex; flex-wrap: wrap; gap: 14px; margin-top: 8px; font-size: 12px; color: var(--muted); }}
  .legend-item {{ display: inline-flex; align-items: center; gap: 6px; }}
  .swatch {{ width: 12px; height: 3px; border-radius: 2px; display: inline-block; }}
  ul {{ margin: 0; padding-left: 20px; color: #fca5a5; font-size: 13px; }}
  footer {{ color: var(--muted); font-size: 12px; text-align: center; margin-top: 28px; }}
</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>ATLAS Quant Research Lab — {html.escape(report.symbol)} ({html.escape(report.timeframe)})</h1>
      <div class="sub">Read-Only Paper-Trading Research Audit | Generated: {html.escape(report.generated_at.isoformat())}{html.escape(resample_note)}</div>
    </div>
    <span class="badge {status_class}">VERDICT: {html.escape(status_label)}</span>
  </header>

  <div class="kpis">
    <div class="card">
      <div class="kpi-label">Candles Audited</div>
      <div class="kpi-val">{dq.row_count:,} <span class="sub">(gaps: {dq.gap_count}, {dq.gap_ratio:.2%})</span></div>
    </div>
    <div class="card">
      <div class="kpi-label">Market Regime</div>
      <div class="kpi-val" style="font-size:15px">{html.escape(regime_label)}</div>
    </div>
    <div class="card">
      <div class="kpi-label">Top Ranked Score</div>
      <div class="kpi-val" style="font-size:15px">{html.escape(best_score)}</div>
    </div>
    <div class="card">
      <div class="kpi-label">Gross Alpha Winners</div>
      <div class="kpi-val">{gross_winners} / {batch.total_candidates if batch else 0}</div>
    </div>
  </div>

  <section class="card">
    <h2>1. Deployment Gate Audit</h2>
    {reasons_html}
  </section>

  <section class="card">
    <h2>2. Strategy Tournament Leaderboard (Default Taker Friction: 0.30% RT)</h2>
    <div style="overflow-x:auto">
      <table>
        <thead>
          <tr>
            <th>Rank</th><th>Candidate</th><th class="num">Score</th><th class="num">Return</th>
            <th class="num">Max DD</th><th class="num">Trades</th><th class="num">Win%</th>
            <th class="num">PF</th><th>Eval</th><th>Walk-Fwd</th><th>Accepted</th>
          </tr>
        </thead>
        <tbody>
          {"".join(leaderboard_rows) or "<tr><td colspan='11'>No evaluated candidates.</td></tr>"}
        </tbody>
      </table>
    </div>
  </section>

  <section class="card">
    <h2>3. Execution Friction Sensitivity (Gross Alpha vs Cost Drag)</h2>
    <div style="overflow-x:auto">
      <table>
        <thead>
          <tr>
            <th>Candidate</th><th class="num">Trades</th>
            <th class="num">Gross (0.00% RT)</th><th class="num">Maker (0.08% RT)</th>
            <th class="num">Taker (0.30% RT)</th><th class="num">Total Cost Drag</th><th>Alpha Diagnosis</th>
          </tr>
        </thead>
        <tbody>
          {"".join(friction_rows) or "<tr><td colspan='7'>No friction sweep data.</td></tr>"}
        </tbody>
      </table>
    </div>
  </section>

  <section class="card">
    <h2>4. Monte Carlo Bootstrap Tail-Risk Stress Test</h2>
    <div style="overflow-x:auto">
      <table>
        <thead>
          <tr>
            <th>Candidate</th><th class="num">Sims</th><th class="num">Trades</th>
            <th class="num">P05 Return</th><th class="num">Median Return</th><th class="num">P95 Return</th>
            <th class="num">P95 Max DD</th><th class="num">P99 Max DD</th><th class="num">Prob(Loss)</th>
          </tr>
        </thead>
        <tbody>
          {"".join(mc_rows) or "<tr><td colspan='9'>No Monte Carlo data.</td></tr>"}
        </tbody>
      </table>
    </div>
  </section>

  <section class="card">
    <h2>5. Realized Equity & Drawdown Trajectories</h2>
    {eq_svg}
    <div style="height:22px"></div>
    {dd_svg}
  </section>

  <footer>
    ATLAS Local Paper-Trading Research System — Strictly Read-Only Report | No Live Orders | Deterministic Gate Enforced
  </footer>
</div>
</body>
</html>
"""


def write_html_report(report: QuantLabReport, output_path: Path | str) -> Path:
    resolved = Path(output_path).resolve()
    if resolved.suffix.lower() == ".db" or "atlas.db" in resolved.name.lower():
        raise ValueError("Refusing to write HTML report over a database file")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    resolved.write_text(render_html_dashboard(report), encoding="utf-8")
    return resolved


# ---------------------------------------------------------------------------
# Read-only CLI entrypoint
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.quant_report",
        description="Generate a read-only ATLAS Quant Lab report (friction sweep + Monte Carlo + HTML dashboard).",
    )
    parser.add_argument("--symbol", type=str, default="BTCUSDT")
    parser.add_argument("--timeframe", type=str, default="1m")
    parser.add_argument(
        "--resample",
        type=str,
        default=None,
        help="Optional target timeframe for causal resampling from --timeframe (e.g. 5m, 15m).",
    )
    parser.add_argument("--train-bars", type=int, default=60)
    parser.add_argument("--test-bars", type=int, default=20)
    parser.add_argument("--step-bars", type=int, default=20)
    parser.add_argument("--mc-runs", type=int, default=1000, help="Monte Carlo bootstrap simulations (default: 1000).")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed (default: 42).")
    parser.add_argument("--output", type=str, default=None, help="Output HTML file path.")
    parser.add_argument("--open", dest="open_browser", action="store_true", help="Open generated HTML report in browser.")
    parser.add_argument("--json", action="store_true", help="Print strict JSON summary to stdout.")
    args = parser.parse_args(argv)

    symbol = args.symbol.strip().upper()
    timeframe = args.timeframe.strip()
    resample_to = args.resample.strip() if args.resample else None

    report = build_quant_lab_report(
        symbol=symbol,
        timeframe=timeframe,
        resample_to=resample_to,
        walk_forward_config=WalkForwardConfig(
            train_bars=args.train_bars,
            test_bars=args.test_bars,
            step_bars=args.step_bars,
            minimum_train_trades=0,
            minimum_test_trades=0,
        ),
        mc_simulations=args.mc_runs,
        mc_seed=args.seed,
    )

    effective_tf = report.timeframe
    out_path = (
        Path(args.output)
        if args.output
        else DEFAULT_REPORTS_DIR / f"quant_report_{symbol}_{effective_tf}.html"
    )
    saved = write_html_report(report, out_path)

    if args.json:
        print(json.dumps(report.to_dict(), indent=2, allow_nan=False))
    else:
        print(f"Quant Lab HTML report generated: {saved}")
        if report.regime is not None:
            print(
                f"Detected Market Regime: {report.regime.regime} "
                f"(trend={report.regime.trend_direction}, atr={report.regime.atr_pct:.2f}%)"
            )
        print()
        print("Friction Sensitivity (Gross Alpha vs Taker Cost Drag):")
        for fa in report.friction_audits:
            tag = "GROSS ALPHA" if fa.has_gross_alpha else "NO ALPHA"
            print(
                f"  {fa.candidate_id:<24} trades={fa.trade_count:>3d} | "
                f"gross={fa.gross_return_pct:+6.2f}% | maker={fa.maker_return_pct:+6.2f}% | "
                f"taker={fa.taker_return_pct:+6.2f}% | drag=-{fa.cost_drag_pct:.2f}% [{tag}]"
            )

    if args.open_browser:
        webbrowser.open(saved.as_uri())

    return 0


if __name__ == "__main__":
    raise SystemExit(main())