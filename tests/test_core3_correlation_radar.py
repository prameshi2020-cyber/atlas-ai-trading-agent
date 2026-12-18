from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

from app.analysis.core3_correlation_radar import (
    RadarInputError,
    TriggerHint,
    build_core3_radar_report,
    write_radar_artifacts,
)
from scripts.run_core3_correlation_radar import main as radar_main


def _write_csv(path: Path, rows: list[tuple[str, float, float, float, float]]) -> None:
    lines = ["date,open,high,low,close"]
    for day, o, h, l, c in rows:
        lines.append(f"{day},{o},{h},{l},{c}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _synthetic_bars(n: int, start_price: float, step_pct: float, phase: float = 0.0) -> list[tuple[str, float, float, float, float]]:
    start = date(2026, 1, 1)
    out: list[tuple[str, float, float, float, float]] = []
    px = start_price
    for i in range(n):
        day = (start + timedelta(days=i)).isoformat()
        drift = step_pct + (0.004 if (i + int(phase)) % 2 == 0 else -0.003)
        nxt = max(1.0, px * (1.0 + drift))
        high = max(px, nxt) * 1.01
        low = min(px, nxt) * 0.99
        out.append((day, px, high, low, nxt))
        px = nxt
    return out


def test_happy_path_schema_and_ranking(tmp_path: Path) -> None:
    data_dir = tmp_path / "csv"
    data_dir.mkdir()
    _write_csv(data_dir / "BTCUSDT_1d.csv", _synthetic_bars(80, 90000.0, 0.002, phase=0))
    _write_csv(data_dir / "ETHUSDT_1d.csv", _synthetic_bars(80, 3200.0, 0.002, phase=0))
    _write_csv(data_dir / "PAXGUSDT_1d.csv", _synthetic_bars(80, 2650.0, 0.0005, phase=1))

    hints = {
        "BTCUSDT": TriggerHint("BTCUSDT", state="CASH", distance_to_trigger_pct=9.2),
        "ETHUSDT": TriggerHint("ETHUSDT", state="CASH", distance_to_trigger_pct=-6.5),
        "PAXGUSDT": TriggerHint("PAXGUSDT", state="CASH", distance_to_trigger_pct=2.1),
    }

    report = build_core3_radar_report(
        data_dir=data_dir,
        trigger_hints=hints,
        generated_at_utc="2026-12-18T19:00:00Z",
    )

    assert report["schema_version"] == "1.0.0"
    assert report["mode"] == "advisory_only"
    assert report["status"] == "OK"
    assert report["degraded_reasons"] == []
    assert [r["symbol"] for r in report["trigger_radar"]] == ["PAXGUSDT", "ETHUSDT", "BTCUSDT"]
    assert [r["rank_closest"] for r in report["trigger_radar"]] == [1, 2, 3]

    out_dir = tmp_path / "out"
    json_path, md_path = write_radar_artifacts(report, out_dir)
    loaded = json.loads(json_path.read_text(encoding="utf-8"))
    assert loaded == report
    assert md_path.exists()
    assert "Core-3 Correlation & Trigger Radar" in md_path.read_text(encoding="utf-8")


def test_correlation_bounds_and_concentration_flag(tmp_path: Path) -> None:
    data_dir = tmp_path / "csv"
    data_dir.mkdir()
    bars = _synthetic_bars(40, 100.0, 0.005, phase=0)
    _write_csv(data_dir / "BTCUSDT_1d.csv", bars)
    _write_csv(data_dir / "ETHUSDT_1d.csv", bars)
    _write_csv(data_dir / "PAXGUSDT_1d.csv", _synthetic_bars(40, 200.0, -0.002, phase=1))

    report = build_core3_radar_report(data_dir=data_dir, windows_days=[20])
    win20 = report["correlations"]["window_20d"]
    assert win20["BTCUSDT-ETHUSDT"] == pytest.approx(1.0, abs=1e-4)
    for val in win20.values():
        assert val is not None and -1.0 <= val <= 1.0
    assert report["correlations"]["crypto_concentration_flag"] is True


def test_degraded_short_history_fail_closed(tmp_path: Path) -> None:
    data_dir = tmp_path / "csv"
    data_dir.mkdir()
    for sym in ("BTCUSDT", "ETHUSDT", "PAXGUSDT"):
        _write_csv(data_dir / f"{sym}_1d.csv", _synthetic_bars(30, 100.0, 0.001))

    report = build_core3_radar_report(data_dir=data_dir, windows_days=[20, 60])
    assert report["status"] == "DEGRADED"
    assert "insufficient_overlap_for_60d" in report["degraded_reasons"]
    assert report["correlations"]["window_60d"] == {
        "BTCUSDT-ETHUSDT": None,
        "BTCUSDT-PAXGUSDT": None,
        "ETHUSDT-PAXGUSDT": None,
    }


def test_missing_or_corrupt_csv_rejected(tmp_path: Path) -> None:
    data_dir = tmp_path / "csv"
    data_dir.mkdir()
    _write_csv(data_dir / "BTCUSDT_1d.csv", _synthetic_bars(25, 100.0, 0.001))
    _write_csv(data_dir / "ETHUSDT_1d.csv", _synthetic_bars(25, 100.0, 0.001))
    (data_dir / "PAXGUSDT_1d.csv").write_text("date,open,high,low\n2026-01-01,1,2,0.5\n", encoding="utf-8")

    with pytest.raises(RadarInputError):
        build_core3_radar_report(data_dir=data_dir)

    out_dir = tmp_path / "out"
    rc = radar_main(["--data-dir", str(data_dir), "--output-dir", str(out_dir)])
    assert rc == 2
    assert not (out_dir / "latest.json").exists()


def test_cli_blocks_trading_and_risk_imports(tmp_path: Path) -> None:
    import subprocess

    data_dir = tmp_path / "csv"
    data_dir.mkdir()
    for sym in ("BTCUSDT", "ETHUSDT", "PAXGUSDT"):
        _write_csv(data_dir / f"{sym}_1d.csv", _synthetic_bars(35, 100.0, 0.001))

    out_dir = tmp_path / "out"
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "run_core3_correlation_radar.py"
    probe = (
        "import runpy, sys; "
        f"sys.argv = [{str(script_path)!r}, '--data-dir', {str(data_dir)!r}, '--output-dir', {str(out_dir)!r}]; "
        "rc = 0\n"
        "try:\n"
        f"    runpy.run_path({str(script_path)!r}, run_name='__main__')\n"
        "except SystemExit as exc:\n"
        "    rc = int(exc.code) if exc.code is not None else 0\n"
        "assert rc == 0, f'rc={rc}'\n"
        "leaked = sorted(m for m in sys.modules if m.startswith(('app.trading', 'app.risk')))\n"
        "assert not leaked, f'leaked modules: {leaked}'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
def test_load_trigger_hints_real_assets_schema(tmp_path: Path) -> None:
    from app.analysis.core3_correlation_radar import load_trigger_hints_from_advisory_json

    advisory_path = tmp_path / "latest_core3.json"
    advisory_path.write_text(
        json.dumps(
            {
                "mode": "OFFLINE_ADVISORY_ONLY",
                "assets": [
                    {
                        "symbol": "BTCUSDT",
                        "latest_state": "CASH",
                        "latest_distance_to_trigger_pct": 40.7535,
                    },
                    {
                        "symbol": "ETHUSDT",
                        "latest_state": "CASH",
                        "latest_distance_to_trigger_pct": -27.6153,
                    },
                    {
                        "symbol": "PAXGUSDT",
                        "latest_state": "LONG",
                        "latest_distance_to_trigger_pct": 4.0617,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    hints = load_trigger_hints_from_advisory_json(advisory_path)
    assert hints["BTCUSDT"].state == "CASH"
    assert hints["BTCUSDT"].distance_to_trigger_pct == pytest.approx(40.7535)
    assert hints["ETHUSDT"].distance_to_trigger_pct == pytest.approx(-27.6153)
    assert hints["PAXGUSDT"].state == "LONG"
    assert hints["PAXGUSDT"].distance_to_trigger_pct == pytest.approx(4.0617)
