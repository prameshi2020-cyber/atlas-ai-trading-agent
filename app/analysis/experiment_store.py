"""
Dedicated, append-only SQLite experiment ledger for ATLAS research runs.

Safety boundary:
- Writes ONLY to a separate research database (default:
  ``data/research_experiments.db``) and explicitly refuses to open or write
  to ``atlas.db`` or ``market_feed.sqlite``.
- Preserves SHA-256 request, dataset, configuration, and candidate evaluation
  fingerprints for full auditability and reproducible comparisons.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import sqlite3
from typing import Any

from app.analysis.research_gate import BatchResearchGateOutcome, ResearchGateOutcome

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EXPERIMENT_DB_PATH = PROJECT_ROOT / "data" / "research_experiments.db"
_PROTECTED_DB_NAMES = frozenset({"atlas.db", "market_feed.sqlite"})


def _validate_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")


def _normalize_filter(value: str | None, *, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{label} must be a string or None")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{label} must be non-empty when supplied")
    return normalized


def _finite_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _compute_run_id(outcome: ResearchGateOutcome) -> str:
    request_fp = (
        outcome.batch_result.request.fingerprint
        if outcome.batch_result is not None
        else hashlib.sha256(
            json.dumps(outcome.data_quality.to_dict(), sort_keys=True).encode("utf-8")
        ).hexdigest()
    )
    raw = (
        f"{outcome.evaluated_at.isoformat()}|"
        f"{outcome.data_quality.symbol}|"
        f"{outcome.data_quality.timeframe}|"
        f"{request_fp}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class ResearchExperimentStore:
    """Append-only SQLite store for research gate outcomes and leaderboards."""

    def __init__(self, db_path: Path | str = DEFAULT_EXPERIMENT_DB_PATH) -> None:
        resolved = Path(db_path).resolve()
        if resolved.name.casefold() in _PROTECTED_DB_NAMES:
            raise ValueError(
                "ResearchExperimentStore refuses protected database paths "
                "(atlas.db and market_feed.sqlite); use a dedicated research database"
            )
        self._db_path = resolved
        self._initialize()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self._db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _initialize(self) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS research_runs (
                    run_id TEXT PRIMARY KEY,
                    evaluated_at TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    approved INTEGER NOT NULL,
                    verdict TEXT NOT NULL,
                    quality_passed INTEGER NOT NULL,
                    selected_candidate_id TEXT,
                    selected_strategy_id TEXT,
                    dataset_fingerprint TEXT,
                    request_fingerprint TEXT,
                    configuration_fingerprint TEXT,
                    payload_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_research_runs_symbol_tf_time
                ON research_runs(symbol, timeframe, evaluated_at DESC)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS candidate_results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL REFERENCES research_runs(run_id),
                    candidate_id TEXT NOT NULL,
                    strategy_id TEXT NOT NULL,
                    evaluation_fingerprint TEXT NOT NULL,
                    score REAL,
                    accepted INTEGER NOT NULL,
                    evaluation_decision TEXT NOT NULL,
                    robustness_decision TEXT NOT NULL,
                    total_return_pct REAL,
                    max_drawdown_pct REAL,
                    total_trades INTEGER,
                    win_rate_pct REAL,
                    profit_factor REAL,
                    oos_pass_rate_pct REAL,
                    aggregate_oos_return_pct REAL,
                    UNIQUE(run_id, candidate_id)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_candidate_results_score
                ON candidate_results(accepted DESC, score DESC)
                """
            )
            for table in ("research_runs", "candidate_results"):
                conn.execute(
                    f"""
                    CREATE TRIGGER IF NOT EXISTS {table}_no_update
                    BEFORE UPDATE ON {table}
                    BEGIN
                        SELECT RAISE(ABORT, '{table} is append-only');
                    END
                    """
                )
                conn.execute(
                    f"""
                    CREATE TRIGGER IF NOT EXISTS {table}_no_delete
                    BEFORE DELETE ON {table}
                    BEGIN
                        SELECT RAISE(ABORT, '{table} is append-only');
                    END
                    """
                )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _record_outcome(conn: sqlite3.Connection, outcome: ResearchGateOutcome) -> str:
        """Insert one outcome inside the caller's transaction, rejecting ID collisions."""
        run_id = _compute_run_id(outcome)
        dec = outcome.deployment_decision
        batch = outcome.batch_result

        verdict = dec.verdict if dec is not None else "DATA_BLOCKED"
        selected_candidate_id = dec.candidate_id if dec is not None else None
        selected_strategy_id = dec.strategy_id if dec is not None else None
        dataset_fp = batch.request.dataset.fingerprint if batch is not None else None
        request_fp = batch.request.fingerprint if batch is not None else None
        config_fp = batch.request.configuration_fingerprint if batch is not None else None
        payload_json = json.dumps(outcome.to_dict(), sort_keys=True, allow_nan=False)

        conn.execute(
            """
            INSERT INTO research_runs (
                run_id, evaluated_at, symbol, timeframe, approved, verdict,
                quality_passed, selected_candidate_id, selected_strategy_id,
                dataset_fingerprint, request_fingerprint,
                configuration_fingerprint, payload_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id) DO NOTHING
            """,
            (
                run_id,
                outcome.evaluated_at.isoformat(),
                outcome.data_quality.symbol,
                outcome.data_quality.timeframe,
                int(outcome.approved),
                verdict,
                int(outcome.data_quality.passed),
                selected_candidate_id,
                selected_strategy_id,
                dataset_fp,
                request_fp,
                config_fp,
                payload_json,
            ),
        )
        existing = conn.execute(
            "SELECT payload_json FROM research_runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if existing is None or existing["payload_json"] != payload_json:
            raise ValueError("research run ID collision: existing payload differs")

        if batch is not None:
            for item in batch.results:
                score_obj = batch.score_for(item.candidate_id)
                metrics = item.evaluation.metrics
                wf = item.walk_forward_result
                values = (
                    run_id,
                    item.candidate_id,
                    item.candidate.strategy_id,
                    item.evaluation_fingerprint,
                    _finite_or_none(score_obj.score) if score_obj is not None else None,
                    int(score_obj.accepted) if score_obj is not None else 0,
                    item.evaluation.decision,
                    wf.robustness_decision,
                    _finite_or_none(metrics.get("total_return_pct")),
                    _finite_or_none(metrics.get("max_drawdown_pct")),
                    int(metrics.get("total_trades", 0)),
                    _finite_or_none(metrics.get("win_rate_pct")),
                    _finite_or_none(metrics.get("profit_factor")),
                    _finite_or_none(wf.oos_pass_rate_pct),
                    _finite_or_none(wf.aggregate_oos_return_pct),
                )
                conn.execute(
                    """
                    INSERT INTO candidate_results (
                        run_id, candidate_id, strategy_id, evaluation_fingerprint,
                        score, accepted, evaluation_decision, robustness_decision,
                        total_return_pct, max_drawdown_pct, total_trades,
                        win_rate_pct, profit_factor, oos_pass_rate_pct,
                        aggregate_oos_return_pct
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(run_id, candidate_id) DO NOTHING
                    """,
                    values,
                )
                existing_candidate = conn.execute(
                    """
                    SELECT run_id, candidate_id, strategy_id, evaluation_fingerprint,
                           score, accepted, evaluation_decision, robustness_decision,
                           total_return_pct, max_drawdown_pct, total_trades,
                           win_rate_pct, profit_factor, oos_pass_rate_pct,
                           aggregate_oos_return_pct
                    FROM candidate_results
                    WHERE run_id = ? AND candidate_id = ?
                    """,
                    (run_id, item.candidate_id),
                ).fetchone()
                if existing_candidate is None or tuple(existing_candidate) != values:
                    raise ValueError(
                        f"candidate result collision for run {run_id} "
                        f"and candidate {item.candidate_id}"
                    )
        return run_id

    def record_outcome(self, outcome: ResearchGateOutcome) -> str:
        """Persist one outcome atomically and idempotently."""
        if not isinstance(outcome, ResearchGateOutcome):
            raise TypeError("outcome must be a ResearchGateOutcome")
        conn = self._connect()
        try:
            with conn:
                return self._record_outcome(conn, outcome)
        finally:
            conn.close()

    def record_batch(self, batch: BatchResearchGateOutcome) -> list[str]:
        """Persist an entire batch in one transaction; never leave partial batches."""
        if not isinstance(batch, BatchResearchGateOutcome):
            raise TypeError("batch must be a BatchResearchGateOutcome")
        if any(not isinstance(item, ResearchGateOutcome) for item in batch.outcomes):
            raise TypeError("every batch item must be a ResearchGateOutcome")
        conn = self._connect()
        try:
            with conn:
                return [self._record_outcome(conn, item) for item in batch.outcomes]
        finally:
            conn.close()

    def recent_runs(
        self,
        *,
        symbol: str | None = None,
        timeframe: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        _validate_limit(limit)
        symbol = _normalize_filter(symbol, label="symbol")
        timeframe = _normalize_filter(timeframe, label="timeframe")

        clauses: list[str] = []
        params: list[Any] = []
        if symbol is not None:
            clauses.append("symbol = ?")
            params.append(symbol.upper())
        if timeframe is not None:
            clauses.append("timeframe = ?")
            params.append(timeframe)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)

        conn = self._connect()
        try:
            rows = conn.execute(
                f"""
                SELECT
                    run_id, evaluated_at, symbol, timeframe, approved, verdict,
                    quality_passed, selected_candidate_id, selected_strategy_id,
                    dataset_fingerprint, request_fingerprint
                FROM research_runs
                {where_sql}
                ORDER BY evaluated_at DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
            return [
                {
                    "run_id": row["run_id"],
                    "evaluated_at": row["evaluated_at"],
                    "symbol": row["symbol"],
                    "timeframe": row["timeframe"],
                    "approved": bool(row["approved"]),
                    "verdict": row["verdict"],
                    "quality_passed": bool(row["quality_passed"]),
                    "selected_candidate_id": row["selected_candidate_id"],
                    "selected_strategy_id": row["selected_strategy_id"],
                    "dataset_fingerprint": row["dataset_fingerprint"],
                    "request_fingerprint": row["request_fingerprint"],
                }
                for row in rows
            ]
        finally:
            conn.close()

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        """Retrieve the complete immutable outcome and candidate rows for one run."""
        if not isinstance(run_id, str):
            raise TypeError("run_id must be a string")
        if len(run_id) != 64 or any(char not in "0123456789abcdef" for char in run_id):
            raise ValueError("run_id must be a lowercase 64-character SHA-256 hex digest")

        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT payload_json FROM research_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                return None
            try:
                payload = json.loads(row["payload_json"])
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"stored research run {run_id} contains invalid JSON") from exc
            if not isinstance(payload, dict):
                raise RuntimeError(f"stored research run {run_id} payload is not an object")

            candidates = conn.execute(
                """
                SELECT candidate_id, strategy_id, evaluation_fingerprint, score,
                       accepted, evaluation_decision, robustness_decision,
                       total_return_pct, max_drawdown_pct, total_trades,
                       win_rate_pct, profit_factor, oos_pass_rate_pct,
                       aggregate_oos_return_pct
                FROM candidate_results
                WHERE run_id = ?
                ORDER BY candidate_id
                """,
                (run_id,),
            ).fetchall()
            return {
                "run_id": run_id,
                "outcome": payload,
                "candidate_results": [dict(item) for item in candidates],
            }
        finally:
            conn.close()

    def leaderboard(
        self,
        *,
        symbol: str | None = None,
        timeframe: str | None = None,
        accepted_only: bool = False,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        _validate_limit(limit)
        symbol = _normalize_filter(symbol, label="symbol")
        timeframe = _normalize_filter(timeframe, label="timeframe")
        if not isinstance(accepted_only, bool):
            raise TypeError("accepted_only must be a bool")

        clauses: list[str] = []
        params: list[Any] = []
        if symbol is not None:
            clauses.append("r.symbol = ?")
            params.append(symbol.upper())
        if timeframe is not None:
            clauses.append("r.timeframe = ?")
            params.append(timeframe)
        if accepted_only:
            clauses.append("c.accepted = 1")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)

        conn = self._connect()
        try:
            rows = conn.execute(
                f"""
                SELECT
                    r.evaluated_at, r.symbol, r.timeframe, r.verdict,
                    c.candidate_id, c.strategy_id, c.score, c.accepted,
                    c.evaluation_decision, c.robustness_decision,
                    c.total_return_pct, c.max_drawdown_pct, c.total_trades,
                    c.win_rate_pct, c.profit_factor, c.oos_pass_rate_pct,
                    c.aggregate_oos_return_pct
                FROM candidate_results c
                JOIN research_runs r ON r.run_id = c.run_id
                {where_sql}
                ORDER BY c.accepted DESC, c.score DESC, r.evaluated_at DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
            return [
                {
                    "evaluated_at": row["evaluated_at"],
                    "symbol": row["symbol"],
                    "timeframe": row["timeframe"],
                    "verdict": row["verdict"],
                    "candidate_id": row["candidate_id"],
                    "strategy_id": row["strategy_id"],
                    "score": row["score"],
                    "accepted": bool(row["accepted"]),
                    "evaluation_decision": row["evaluation_decision"],
                    "robustness_decision": row["robustness_decision"],
                    "total_return_pct": row["total_return_pct"],
                    "max_drawdown_pct": row["max_drawdown_pct"],
                    "total_trades": row["total_trades"],
                    "win_rate_pct": row["win_rate_pct"],
                    "profit_factor": row["profit_factor"],
                    "oos_pass_rate_pct": row["oos_pass_rate_pct"],
                    "aggregate_oos_return_pct": row["aggregate_oos_return_pct"],
                }
                for row in rows
            ]
        finally:
            conn.close()

    def export_markdown_report(
        self,
        *,
        symbol: str | None = None,
        limit: int = 15,
    ) -> str:
        """Render a clean Markdown leaderboard from persisted research runs."""
        rows = self.leaderboard(symbol=symbol, limit=limit)
        if not rows:
            return "# ATLAS Research Leaderboard\n\nNo recorded experiments yet."

        lines = [
            "# ATLAS Research Leaderboard",
            "",
            "| Symbol | TF | Candidate | Strategy | Score | Return % | Max DD % | Trades | OOS Pass % | Accepted |",
            "| :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | :---: |",
        ]
        for row in rows:
            score = f"{row['score']:.2f}" if row["score"] is not None else "n/a"
            ret = f"{row['total_return_pct']:.2f}" if row["total_return_pct"] is not None else "n/a"
            dd = f"{row['max_drawdown_pct']:.2f}" if row["max_drawdown_pct"] is not None else "n/a"
            oos = f"{row['oos_pass_rate_pct']:.1f}" if row["oos_pass_rate_pct"] is not None else "n/a"
            lines.append(
                f"| {row['symbol']} | {row['timeframe']} | `{row['candidate_id']}` | "
                f"`{row['strategy_id']}` | {score} | {ret} | {dd} | "
                f"{row['total_trades']} | {oos} | {'YES' if row['accepted'] else 'NO'} |"
            )
        return "\n".join(lines)