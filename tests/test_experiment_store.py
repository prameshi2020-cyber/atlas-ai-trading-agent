from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import sqlite3

import pytest

from app.analysis.research_gate import (
    BatchResearchGateOutcome,
    DataQualityReport,
    ResearchGateOutcome,
)
import app.analysis.experiment_store as experiment_store_module
from app.analysis.experiment_store import ResearchExperimentStore

TS = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)


def outcome(*, row_count: int = 100, issue: str = "fixture") -> ResearchGateOutcome:
    quality = DataQualityReport(
        symbol="BTCUSDT",
        timeframe="1h",
        passed=False,
        row_count=row_count,
        duplicate_timestamps=0,
        out_of_order_timestamps=0,
        invalid_ohlc_bars=0,
        non_positive_price_bars=0,
        negative_volume_bars=0,
        zero_volume_bars=0,
        gap_count=0,
        gap_ratio=0.0,
        extreme_jump_bars=0,
        issues=(issue,),
    )
    return ResearchGateOutcome(
        evaluated_at=TS,
        data_quality=quality,
        batch_result=None,
        deployment_decision=None,
    )


def test_store_refuses_protected_database_paths(tmp_path):
    for name in ("atlas.db", "ATLAS.DB", "market_feed.sqlite", "MARKET_FEED.SQLITE"):
        with pytest.raises(ValueError, match="protected"):
            ResearchExperimentStore(tmp_path / name)


def test_store_refuses_symlink_alias_to_protected_database(tmp_path):
    protected = tmp_path / "atlas.db"
    protected.write_bytes(b"do not touch")
    alias = tmp_path / "research.db"
    try:
        alias.symlink_to(protected)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is unavailable on this host")

    with pytest.raises(ValueError, match="protected"):
        ResearchExperimentStore(alias)
    assert protected.read_bytes() == b"do not touch"


def test_record_outcome_is_idempotent(tmp_path):
    store = ResearchExperimentStore(tmp_path / "research_experiments.db")
    item = outcome()
    first = store.record_outcome(item)
    second = store.record_outcome(item)

    assert first == second
    assert len(store.recent_runs()) == 1


def test_get_run_returns_complete_outcome_payload(tmp_path):
    store = ResearchExperimentStore(tmp_path / "research_experiments.db")
    item = outcome()
    run_id = store.record_outcome(item)

    result = store.get_run(run_id)
    assert result is not None
    assert result["run_id"] == run_id
    assert result["outcome"] == item.to_dict()
    assert result["candidate_results"] == []
    assert store.get_run("f" * 64) is None


@pytest.mark.parametrize("run_id", ["", "ABC" * 22, "g" * 64, None])
def test_get_run_rejects_malformed_identifiers(tmp_path, run_id):
    store = ResearchExperimentStore(tmp_path / "research_experiments.db")
    expected = TypeError if run_id is None else ValueError
    with pytest.raises(expected, match="run_id"):
        store.get_run(run_id)


def test_run_id_collision_with_different_payload_fails_closed(tmp_path, monkeypatch):
    store = ResearchExperimentStore(tmp_path / "research_experiments.db")
    monkeypatch.setattr(experiment_store_module, "_compute_run_id", lambda _: "a" * 64)

    store.record_outcome(outcome(row_count=100, issue="first"))
    with pytest.raises(ValueError, match="collision"):
        store.record_outcome(outcome(row_count=101, issue="different"))

    rows = store.recent_runs()
    assert len(rows) == 1


def test_record_batch_validates_all_items_before_writing(tmp_path):
    store = ResearchExperimentStore(tmp_path / "research_experiments.db")
    batch = BatchResearchGateOutcome(evaluated_at=TS, outcomes=(outcome(), object()))

    with pytest.raises(TypeError, match="ResearchGateOutcome"):
        store.record_batch(batch)

    assert store.recent_runs() == []


def test_record_batch_rolls_back_every_run_on_mid_batch_collision(tmp_path, monkeypatch):
    store = ResearchExperimentStore(tmp_path / "research_experiments.db")
    monkeypatch.setattr(experiment_store_module, "_compute_run_id", lambda _: "b" * 64)
    batch = BatchResearchGateOutcome(
        evaluated_at=TS,
        outcomes=(outcome(row_count=100), outcome(row_count=101)),
    )

    with pytest.raises(ValueError, match="collision"):
        store.record_batch(batch)

    assert store.recent_runs() == []


@pytest.mark.parametrize("table", ["research_runs", "candidate_results"])
@pytest.mark.parametrize("operation", ["UPDATE", "DELETE"])
def test_ledger_tables_reject_mutation(tmp_path, table, operation):
    store = ResearchExperimentStore(tmp_path / "research_experiments.db")
    store.record_outcome(outcome())
    conn = sqlite3.connect(store.db_path)
    try:
        if table == "candidate_results":
            run_id = store.recent_runs()[0]["run_id"]
            conn.execute(
                """
                INSERT INTO candidate_results (
                    run_id, candidate_id, strategy_id, evaluation_fingerprint,
                    accepted, evaluation_decision, robustness_decision
                ) VALUES (?, 'candidate-1', 'baseline', 'fingerprint', 0, 'HOLD', 'BLOCKED')
                """,
                (run_id,),
            )
            conn.commit()
        if operation == "UPDATE":
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(f"UPDATE {table} SET rowid = rowid")
        else:
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(f"DELETE FROM {table}")
    finally:
        conn.close()


@pytest.mark.parametrize("limit", [True, 0, -1, 1.5, "2"])
def test_recent_runs_rejects_invalid_limit(tmp_path, limit):
    store = ResearchExperimentStore(tmp_path / "research_experiments.db")
    with pytest.raises(ValueError, match="limit"):
        store.recent_runs(limit=limit)


def test_filters_require_nonblank_strings(tmp_path):
    store = ResearchExperimentStore(tmp_path / "research_experiments.db")
    with pytest.raises(ValueError, match="symbol"):
        store.recent_runs(symbol="  ")
    with pytest.raises(ValueError, match="timeframe"):
        store.leaderboard(timeframe="  ")
    with pytest.raises(TypeError, match="accepted_only"):
        store.leaderboard(accepted_only=1)


def test_concurrent_identical_recordings_are_idempotent(tmp_path):
    store = ResearchExperimentStore(tmp_path / "research_experiments.db")
    item = outcome()

    with ThreadPoolExecutor(max_workers=6) as pool:
        run_ids = list(pool.map(store.record_outcome, [item] * 12))

    assert len(set(run_ids)) == 1
    assert len(store.recent_runs()) == 1
