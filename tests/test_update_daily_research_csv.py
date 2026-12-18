from __future__ import annotations

import ast
import io
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from scripts.update_daily_research_csv import (
    EXPECTED_HEADER,
    load_existing_csv,
    parse_binance_daily_zip,
    update_symbol_csv,
)


def _make_zip(symbol: str, day: date, row_csv: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{symbol}-1d-{day.isoformat()}.csv", row_csv + "\n")
    return buf.getvalue()


def _write_seed_csv(path: Path) -> None:
    lines = [
        ",".join(EXPECTED_HEADER),
        "2026-11-29T00:00:00+00:00,100.0,105.0,98.0,102.0,500.0",
        "2026-11-30T00:00:00+00:00,102.0,108.0,101.0,107.0,600.0",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def test_parse_supports_both_microsecond_and_millisecond_timestamps() -> None:
    day = date(2026, 12, 1)
    ts_sec = int(datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc).timestamp())

    zip_us = _make_zip("BTCUSDT", day, f"{ts_sec * 1_000_000},100,110,95,105,123.45,0,0,0,0,0,0")
    zip_ms = _make_zip("BTCUSDT", day, f"{ts_sec * 1_000},100,110,95,105,123.45,0,0,0,0,0,0")

    bar_us = parse_binance_daily_zip(zip_us, expected_day=day)
    bar_ms = parse_binance_daily_zip(zip_ms, expected_day=day)

    assert bar_us == bar_ms
    assert bar_us.timestamp == datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    assert bar_us.close == 105.0


def test_update_merges_atomically_and_is_idempotent(tmp_path: Path) -> None:
    csv_path = tmp_path / "BTCUSDT_1d_6y.csv"
    _write_seed_csv(csv_path)

    ts1 = int(datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000
    ts2 = int(datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000
    payloads = {
        date(2026, 12, 1): _make_zip("BTCUSDT", date(2026, 12, 1), f"{ts1},107,112,106,111,700,0,0,0,0,0,0"),
        date(2026, 12, 2): _make_zip("BTCUSDT", date(2026, 12, 2), f"{ts2},111,115,109,114,800,0,0,0,0,0,0"),
    }

    calls: list[date] = []

    def fake_fetch(sym: str, day: date) -> bytes | None:
        calls.append(day)
        return payloads.get(day)

    # Dry-run should not mutate file
    s_dry = update_symbol_csv(
        symbol="BTCUSDT",
        csv_path=csv_path,
        end_date=date(2026, 12, 2),
        dry_run=True,
        fetcher=fake_fetch,
    )
    assert s_dry.bars_added == 2
    assert len(load_existing_csv(csv_path)) == 2

    # Real write appends both bars
    calls.clear()
    s_write = update_symbol_csv(
        symbol="BTCUSDT",
        csv_path=csv_path,
        end_date=date(2026, 12, 2),
        dry_run=False,
        fetcher=fake_fetch,
    )
    assert s_write.bars_added == 2
    assert s_write.new_last_date == date(2026, 12, 2)
    assert len(load_existing_csv(csv_path)) == 4

    # Re-running is idempotent with zero fetch calls
    calls.clear()
    s_again = update_symbol_csv(
        symbol="BTCUSDT",
        csv_path=csv_path,
        end_date=date(2026, 12, 2),
        dry_run=False,
        fetcher=fake_fetch,
    )
    assert s_again.bars_added == 0
    assert calls == []


def test_update_stops_cleanly_on_trailing_404_without_gaps(tmp_path: Path) -> None:
    csv_path = tmp_path / "ETHUSDT_1d_6y.csv"
    _write_seed_csv(csv_path)

    ts1 = int(datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000
    payloads = {
        date(2026, 12, 1): _make_zip("ETHUSDT", date(2026, 12, 1), f"{ts1},107,112,106,111,700,0,0,0,0,0,0"),
    }

    summary = update_symbol_csv(
        symbol="ETHUSDT",
        csv_path=csv_path,
        end_date=date(2026, 12, 3),
        dry_run=False,
        fetcher=lambda sym, day: payloads.get(day),
    )
    assert summary.bars_added == 1
    assert summary.new_last_date == date(2026, 12, 1)
    assert summary.stopped_on_404_date == date(2026, 12, 2)


def test_rejects_database_paths_and_corrupt_ohlc(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="database"):
        load_existing_csv(tmp_path / "atlas.db")

    day = date(2026, 12, 1)
    ts1 = int(datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000
    # high < low is invalid
    bad_zip = _make_zip("BTCUSDT", day, f"{ts1},100,90,95,98,10,0,0,0,0,0,0")
    with pytest.raises(ValueError, match="inconsistent OHLC"):
        parse_binance_daily_zip(bad_zip, expected_day=day)


def test_updater_respects_offline_import_boundary() -> None:
    src = Path("scripts/update_daily_research_csv.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden = ("app.trading", "app.risk", "app.database")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden)
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(forbidden)


def test_fetch_vision_zip_retries_on_remote_disconnected(monkeypatch: pytest.MonkeyPatch) -> None:
    import http.client
    from scripts import update_daily_research_csv as mod

    calls = {"n": 0}

    class _FakeResp:
        status = 200
        def read(self) -> bytes:
            return b"PK_FAKE_ZIP"
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=20.0):
        calls["n"] += 1
        if calls["n"] < 3:
            raise http.client.RemoteDisconnected("Remote end closed connection")
        return _FakeResp()

    monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(mod.time, "sleep", lambda _: None)

    data = mod.fetch_vision_zip("BTCUSDT", date(2026, 12, 1), max_retries=4, backoff_seconds=0.01)
    assert data == b"PK_FAKE_ZIP"
    assert calls["n"] == 3
