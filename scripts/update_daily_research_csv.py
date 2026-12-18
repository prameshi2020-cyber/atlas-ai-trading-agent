"""
Offline-to-ATLAS-core daily OHLCV CSV updater using public Binance Vision archives.

Downloads only fully closed UTC daily klines from:
    https://data.binance.vision/data/spot/daily/klines/{SYMBOL}/1d/{SYMBOL}-1d-{YYYY-MM-DD}.zip

Safety invariants:
- Zero imports from app.trading, app.risk, or app.database.
- Never touches data/atlas.db (explicitly rejects .db paths).
- Validates OHLCV integrity and writes atomically via a temporary file.
"""
from __future__ import annotations

import argparse
import csv
import http.client
import io
import math
import os
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

EXPECTED_HEADER = ["timestamp", "open", "high", "low", "close", "volume"]
VISION_URL_TEMPLATE = (
    "https://data.binance.vision/data/spot/daily/klines/"
    "{symbol}/1d/{symbol}-1d-{day}.zip"
)
DEFAULT_SYMBOLS = ("BTCUSDT", "ETHUSDT", "PAXGUSDT")


@dataclass(frozen=True)
class DailyBar:
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float

    def to_csv_row(self) -> list[str]:
        return [
            self.timestamp.astimezone(timezone.utc).isoformat(),
            str(self.open),
            str(self.high),
            str(self.low),
            str(self.close),
            str(self.volume),
        ]


@dataclass(frozen=True)
class UpdateSummary:
    symbol: str
    csv_path: Path
    previous_last_date: date
    new_last_date: date
    bars_added: int
    stopped_on_404_date: date | None
    dry_run: bool


def _parse_binance_open_time_utc(raw_open_time: str) -> datetime:
    val = int(raw_open_time.strip())
    if val >= 10**14:
        # Microseconds (Binance Vision format from 2025+)
        seconds = val / 1_000_000.0
    elif val >= 10**11:
        # Milliseconds (legacy Binance Vision format)
        seconds = val / 1_000.0
    else:
        raise ValueError(f"unexpected Binance open_time magnitude: {val}")
    return datetime.fromtimestamp(seconds, tz=timezone.utc)


def _validate_bar(bar: DailyBar, expected_day: date | None = None) -> None:
    nums = (bar.open, bar.high, bar.low, bar.close, bar.volume)
    if not all(math.isfinite(x) for x in nums):
        raise ValueError(f"non-finite OHLCV values in bar {bar.timestamp.isoformat()}")
    if min(bar.open, bar.high, bar.low, bar.close) <= 0.0:
        raise ValueError(f"OHLC prices must be positive in bar {bar.timestamp.isoformat()}")
    if bar.volume < 0.0:
        raise ValueError(f"volume cannot be negative in bar {bar.timestamp.isoformat()}")
    if bar.high < max(bar.open, bar.close) or bar.low > min(bar.open, bar.close) or bar.high < bar.low:
        raise ValueError(f"inconsistent OHLC bounds in bar {bar.timestamp.isoformat()}")
    if expected_day is not None and bar.timestamp.astimezone(timezone.utc).date() != expected_day:
        raise ValueError(
            f"bar date {bar.timestamp.date()} does not match expected {expected_day}"
        )


def parse_binance_daily_zip(zip_bytes: bytes, *, expected_day: date) -> DailyBar:
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
        if len(csv_names) != 1:
            raise ValueError(f"expected 1 CSV in zip archive, found {len(csv_names)}")
        text = zf.read(csv_names[0]).decode("utf-8").strip()

    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise ValueError(f"empty CSV inside zip for {expected_day}")

    # Skip optional header if Binance ever includes one
    row_text = lines[1] if lines[0].lower().startswith("open_time") else lines[0]
    parts = next(csv.reader([row_text]))
    if len(parts) < 6:
        raise ValueError(f"malformed kline row for {expected_day}: {row_text!r}")

    bar = DailyBar(
        timestamp=_parse_binance_open_time_utc(parts[0]),
        open=float(parts[1]),
        high=float(parts[2]),
        low=float(parts[3]),
        close=float(parts[4]),
        volume=float(parts[5]),
    )
    _validate_bar(bar, expected_day=expected_day)
    return bar


def fetch_vision_zip(
    symbol: str,
    day: date,
    *,
    timeout: float = 20.0,
    max_retries: int = 4,
    backoff_seconds: float = 0.5,
) -> bytes | None:
    url = VISION_URL_TEMPLATE.format(symbol=symbol.upper(), day=day.isoformat())
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "ATLAS-Research-Updater/1.0",
            "Connection": "close",
        },
    )
    transient_http = {429, 500, 502, 503, 504}
    last_exc: Exception | None = None

    for attempt in range(max_retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"unexpected HTTP {resp.status} for {url}")
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            if exc.code not in transient_http or attempt == max_retries - 1:
                raise
            last_exc = exc
        except (http.client.HTTPException, urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt == max_retries - 1:
                raise
            last_exc = exc

        time.sleep(backoff_seconds * (2 ** attempt))

    if last_exc is not None:
        raise last_exc
    return None


def load_existing_csv(csv_path: Path) -> list[DailyBar]:
    if csv_path.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
        raise ValueError(f"refusing to touch database path: {csv_path}")
    if not csv_path.exists():
        raise FileNotFoundError(f"CSV file not found: {csv_path}")

    bars: list[DailyBar] = []
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if header != EXPECTED_HEADER:
            raise ValueError(f"{csv_path}: expected header {EXPECTED_HEADER}, got {header}")
        for idx, row in enumerate(reader, start=2):
            if not row:
                continue
            if len(row) != 6:
                raise ValueError(f"{csv_path}:{idx}: expected 6 columns, got {len(row)}")
            ts = datetime.fromisoformat(row[0]).astimezone(timezone.utc)
            bar = DailyBar(
                timestamp=ts,
                open=float(row[1]),
                high=float(row[2]),
                low=float(row[3]),
                close=float(row[4]),
                volume=float(row[5]),
            )
            _validate_bar(bar)
            bars.append(bar)

    if not bars:
        raise ValueError(f"{csv_path}: CSV contains no data rows")
    return bars


def write_csv_atomic(csv_path: Path, bars: list[DailyBar]) -> None:
    if csv_path.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
        raise ValueError(f"refusing to write database path: {csv_path}")
    tmp_path = csv_path.with_suffix(csv_path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(EXPECTED_HEADER)
        for bar in bars:
            writer.writerow(bar.to_csv_row())
    os.replace(tmp_path, csv_path)


def update_symbol_csv(
    *,
    symbol: str,
    csv_path: Path,
    end_date: date,
    dry_run: bool = False,
    fetcher: Callable[[str, date], bytes | None] = fetch_vision_zip,
) -> UpdateSummary:
    existing = load_existing_csv(csv_path)
    existing.sort(key=lambda b: b.timestamp)
    prev_last_date = existing[-1].timestamp.astimezone(timezone.utc).date()

    if end_date <= prev_last_date:
        return UpdateSummary(
            symbol=symbol,
            csv_path=csv_path,
            previous_last_date=prev_last_date,
            new_last_date=prev_last_date,
            bars_added=0,
            stopped_on_404_date=None,
            dry_run=dry_run,
        )

    new_bars: list[DailyBar] = []
    stopped_on_404: date | None = None
    cur = prev_last_date + timedelta(days=1)
    while cur <= end_date:
        raw_zip = fetcher(symbol, cur)
        if raw_zip is None:
            stopped_on_404 = cur
            break
        bar = parse_binance_daily_zip(raw_zip, expected_day=cur)
        new_bars.append(bar)
        cur += timedelta(days=1)

    if not new_bars:
        return UpdateSummary(
            symbol=symbol,
            csv_path=csv_path,
            previous_last_date=prev_last_date,
            new_last_date=prev_last_date,
            bars_added=0,
            stopped_on_404_date=stopped_on_404,
            dry_run=dry_run,
        )

    merged_by_ts: dict[datetime, DailyBar] = {b.timestamp: b for b in existing}
    for bar in new_bars:
        merged_by_ts[bar.timestamp] = bar
    merged = [merged_by_ts[ts] for ts in sorted(merged_by_ts)]

    if not dry_run:
        write_csv_atomic(csv_path, merged)

    return UpdateSummary(
        symbol=symbol,
        csv_path=csv_path,
        previous_last_date=prev_last_date,
        new_last_date=merged[-1].timestamp.astimezone(timezone.utc).date(),
        bars_added=len(new_bars),
        stopped_on_404_date=stopped_on_404,
        dry_run=dry_run,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Update offline daily research CSVs from public data.binance.vision archives."
    )
    parser.add_argument(
        "--symbols",
        nargs="+",
        default=list(DEFAULT_SYMBOLS),
        help="Symbols to update (default: BTCUSDT ETHUSDT PAXGUSDT).",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("data/research_ohlcv_ext"),
        help="Directory containing {SYMBOL}_1d_6y.csv files.",
    )
    parser.add_argument(
        "--end-date",
        type=str,
        default=None,
        help="Inclusive UTC end date YYYY-MM-DD (default: yesterday UTC).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and validate missing bars without modifying CSV files.",
    )
    args = parser.parse_args(argv)

    if args.end_date is not None:
        end_day = date.fromisoformat(args.end_date)
    else:
        end_day = (datetime.now(timezone.utc) - timedelta(days=1)).date()

    mode = "DRY-RUN" if args.dry_run else "WRITE"
    print(f"=== ATLAS Daily Research CSV Updater ({mode}, target end_date={end_day.isoformat()}) ===")
    for sym in args.symbols:
        csv_path = args.data_dir / f"{sym.upper()}_1d_6y.csv"
        summary = update_symbol_csv(
            symbol=sym.upper(),
            csv_path=csv_path,
            end_date=end_day,
            dry_run=args.dry_run,
        )
        note = f" (stopped at 404 on {summary.stopped_on_404_date})" if summary.stopped_on_404_date else ""
        print(
            f"  {summary.symbol}: {summary.previous_last_date} -> {summary.new_last_date} "
            f"(+{summary.bars_added} bars){note}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())