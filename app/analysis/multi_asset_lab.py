"""
Multi-symbol comparative research lab and Markdown summary generator for ATLAS.

Architecture guarantees:
- Strictly read-only on ``data/atlas.db`` and paper-trading state; NEVER
  imports ``app.trading``, ``app.risk``, or ``app.strategy``.
- Optionally persists run history and candidate leaderboards into the
  isolated ``ResearchExperimentStore`` (``data/research_experiments.db``).
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from typing import Any

from app.analysis.experiment_store import ResearchExperimentStore
from app.analysis.quant_report import prepare_frame_with_optional_resample
from app.analysis.research import ResearchCandidate
from app.analysis.research_gate import DataQualityConfig, ResearchGateOutcome
from app.analysis.strategy_library import (
    build_default_candidate_suite,
    run_strategy_tournament,
)
from app.analysis.walk_forward import WalkForwardConfig


@dataclass(frozen=True, slots=True)
class MultiAssetLabResult:
    evaluated_at: datetime
    timeframe: str
    outcomes: tuple[ResearchGateOutcome, ...]

    @property
    def total_symbols(self) -> int:
        return len(self.outcomes)

    @property
    def quality_passed_count(self) -> int:
        return sum(1 for item in self.outcomes if item.data_quality.passed)

    @property
    def approved_count(self) -> int:
        return sum(1 for item in self.outcomes if item.approved)

    def top_candidate_per_symbol(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for item in self.outcomes:
            sym = item.data_quality.symbol
            tf = item.data_quality.timeframe
            verdict = (
                item.deployment_decision.verdict
                if item.deployment_decision is not None
                else "DATA_BLOCKED"
            )
            best = (
                item.batch_result.ranked_candidates[0]
                if item.batch_result is not None and item.batch_result.ranked_candidates
                else None
            )
            if best is None:
                rows.append(
                    {
                        "symbol": sym,
                        "timeframe": tf,
                        "verdict": verdict,
                        "candidate_id": None,
                        "score": None,
                        "total_return_pct": None,
                        "max_drawdown_pct": None,
                        "total_trades": 0,
                        "accepted": False,
                    }
                )
            else:
                m = best.metrics_used
                rows.append(
                    {
                        "symbol": sym,
                        "timeframe": tf,
                        "verdict": verdict,
                        "candidate_id": best.candidate_id,
                        "score": round(float(best.score), 2),
                        "total_return_pct": round(float(m.get("total_return_pct", 0.0)), 2),
                        "max_drawdown_pct": round(float(m.get("max_drawdown_pct", 0.0)), 2),
                        "total_trades": int(m.get("total_trades", 0)),
                        "accepted": bool(best.accepted),
                    }
                )
        return rows

    def to_dict(self) -> dict[str, Any]:
        return {
            "evaluated_at": self.evaluated_at.isoformat(),
            "timeframe": self.timeframe,
            "summary": {
                "total_symbols": self.total_symbols,
                "quality_passed": self.quality_passed_count,
                "approved": self.approved_count,
            },
            "top_candidates": self.top_candidate_per_symbol(),
            "outcomes": [item.to_dict() for item in self.outcomes],
        }

    def format_markdown_table(self) -> str:
        lines = [
            f"# ATLAS Multi-Asset Tournament Summary ({self.timeframe})",
            f"Evaluated at: `{self.evaluated_at.isoformat()}` | "
            f"Quality passed: **{self.quality_passed_count}/{self.total_symbols}** | "
            f"Approved: **{self.approved_count}**",
            "",
            "| Symbol | Gate Verdict | Top Candidate | Score | Return % | Max DD % | Trades | Accepted |",
            "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | :---: |",
        ]
        for row in self.top_candidate_per_symbol():
            cand = f"`{row['candidate_id']}`" if row["candidate_id"] else "`None`"
            score = f"{row['score']:.2f}" if row["score"] is not None else "n/a"
            ret = f"{row['total_return_pct']:+.2f}" if row["total_return_pct"] is not None else "n/a"
            dd = f"{row['max_drawdown_pct']:.2f}" if row["max_drawdown_pct"] is not None else "n/a"
            lines.append(
                f"| {row['symbol']} | {row['verdict']} | {cand} | {score} | "
                f"{ret} | {dd} | {row['total_trades']} | {'YES' if row['accepted'] else 'NO'} |"
            )
        return "\n".join(lines)


def run_multi_asset_lab(
    *,
    symbols: Sequence[str] = ("BTCUSDT", "ETHUSDT", "SOLUSDT"),
    timeframe: str = "1m",
    resample_to: str | None = None,
    candidates: Sequence[ResearchCandidate] | None = None,
    quality_config: DataQualityConfig | None = None,
    walk_forward_config: WalkForwardConfig | None = None,
    evaluation_time: datetime | None = None,
    store: ResearchExperimentStore | None = None,
) -> MultiAssetLabResult:
    if isinstance(symbols, (str, bytes)):
        raise TypeError("symbols must be a sequence of symbols, not a single string")

    normalized: list[str] = []
    seen: set[str] = set()
    for raw in symbols:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("every symbol must be a non-empty string")
        sym = raw.strip().upper()
        if sym not in seen:
            seen.add(sym)
            normalized.append(sym)
    if not normalized:
        raise ValueError("symbols cannot be empty")

    now = evaluation_time or datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("evaluation_time must be a timezone-aware datetime")

    suite = tuple(candidates) if candidates is not None else build_default_candidate_suite()
    outcomes: list[ResearchGateOutcome] = []
    effective_tf = timeframe.strip()

    for sym in normalized:
        working_frame, eff_tf, _ = prepare_frame_with_optional_resample(
            symbol=sym,
            timeframe=timeframe,
            resample_to=resample_to,
        )
        effective_tf = eff_tf
        outcome = run_strategy_tournament(
            symbol=sym,
            timeframe=eff_tf,
            raw_frame=working_frame,
            candidates=suite,
            quality_config=quality_config,
            walk_forward_config=walk_forward_config,
            evaluation_time=now,
        )
        if store is not None:
            store.record_outcome(outcome)
        outcomes.append(outcome)

    return MultiAssetLabResult(
        evaluated_at=now,
        timeframe=effective_tf,
        outcomes=tuple(outcomes),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.multi_asset_lab",
        description="Read-only multi-symbol strategy tournament comparison for ATLAS.",
    )
    parser.add_argument(
        "--symbols",
        nargs="+",
        default=["BTCUSDT", "ETHUSDT", "SOLUSDT"],
        help="Symbols to evaluate (default: BTCUSDT ETHUSDT SOLUSDT).",
    )
    parser.add_argument("--timeframe", type=str, default="1m")
    parser.add_argument(
        "--resample",
        type=str,
        default=None,
        help="Optional target timeframe for causal resampling (e.g. 5m, 15m).",
    )
    parser.add_argument("--train-bars", type=int, default=60)
    parser.add_argument("--test-bars", type=int, default=20)
    parser.add_argument("--step-bars", type=int, default=20)
    parser.add_argument(
        "--persist",
        action="store_true",
        help="Persist run results into data/research_experiments.db (never touches atlas.db).",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    exp_store = ResearchExperimentStore() if args.persist else None
    result = run_multi_asset_lab(
        symbols=args.symbols,
        timeframe=args.timeframe,
        resample_to=args.resample.strip() if args.resample else None,
        walk_forward_config=WalkForwardConfig(
            train_bars=args.train_bars,
            test_bars=args.test_bars,
            step_bars=args.step_bars,
            minimum_train_trades=0,
            minimum_test_trades=0,
        ),
        store=exp_store,
    )

    if args.json:
        print(json.dumps(result.to_dict(), indent=2, allow_nan=False))
    else:
        print(result.format_markdown_table())
        if exp_store is not None:
            print(f"\nPersisted to: {exp_store.db_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())