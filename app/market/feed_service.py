"""Standalone, public-only OHLCV feed. Never starts or imports the trading loop."""
from __future__ import annotations

import asyncio
import json
import logging
import math
from logging.handlers import RotatingFileHandler
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config.settings import DEFAULT_SYMBOLS, SUPPORTED_TIMEFRAMES
from app.market.binance import BinanceProvider
from app.market.gateio import GateIoProvider

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "market_feed.sqlite"
STATUS_PATH = DATA_DIR / "market_feed_status.json"
SYMBOLS = tuple(DEFAULT_SYMBOLS)
TIMEFRAMES = tuple(SUPPORTED_TIMEFRAMES)
HISTORY_LIMIT = 1000
MAX_CANDLES_PER_PAIR = 10000
MAX_TICKERS_PER_SYMBOL = 500
POLL_SECONDS = 15
TICKER_POLL_SECONDS = 60
LOG = logging.getLogger("atlas.market_feed")


def _connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS market_candles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL,
            close REAL NOT NULL, volume REAL NOT NULL, timestamp TEXT NOT NULL,
            UNIQUE(symbol, timeframe, timestamp)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_feed_candles_lookup
        ON market_candles(symbol, timeframe, timestamp)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS market_ticks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL, price REAL NOT NULL,
            price_change_24h REAL NOT NULL, high_24h REAL NOT NULL,
            low_24h REAL NOT NULL, volume_24h REAL NOT NULL,
            timestamp TEXT NOT NULL, UNIQUE(symbol, timestamp)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_feed_ticks_lookup
        ON market_ticks(symbol, timestamp)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS feed_state (
            key TEXT PRIMARY KEY, value TEXT NOT NULL
        )
    """)
    conn.commit()
    return conn


def _write_status(payload: dict[str, Any]) -> None:
    temporary = STATUS_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, STATUS_PATH)


def _timeframe_seconds(timeframe: str) -> int:
    unit, amount = timeframe[-1], int(timeframe[:-1])
    return amount * {"m": 60, "h": 3600, "d": 86400}[unit]


def _expected_last_open(timeframe: str, now_epoch: float | None = None) -> int:
    seconds = _timeframe_seconds(timeframe)
    current = int(time.time() if now_epoch is None else now_epoch)
    return (current // seconds) * seconds - seconds


def _earliest_funding_timestamp() -> int | None:
    """Use stored 1h history, capped to Gate.io funding API's 180-day lookback."""
    if not DB_PATH.is_file():
        return None
    uri = f"file:{DB_PATH.resolve().as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            row = conn.execute(
                "SELECT MIN(timestamp) FROM market_candles WHERE timeframe='1h' AND symbol IN (?, ?, ?)",
                SYMBOLS,
            ).fetchone()
        finally:
            conn.close()
        if not row or not row[0]:
            return None
        stamp = datetime.fromisoformat(str(row[0]).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        stored_start = int(stamp.astimezone(timezone.utc).timestamp())
        api_lookback_floor = int(datetime.now(timezone.utc).timestamp()) - 179 * 86400
        return max(stored_start, api_lookback_floor)
    except (sqlite3.Error, ValueError, OSError) as exc:
        LOG.warning("Unable to determine funding-history backfill start: %s", exc)
        return None


def _valid_candle(candle: Any, symbol: str, timeframe: str) -> bool:
    from math import isfinite
    from datetime import datetime
    if getattr(candle, "symbol", None) != symbol or getattr(candle, "timeframe", None) != timeframe:
        return False
    stamp = getattr(candle, "timestamp", None)
    if not isinstance(stamp, datetime) or stamp.tzinfo is None or stamp.utcoffset() is None:
        return False
    values = [getattr(candle, key, None) for key in ("open", "high", "low", "close", "volume")]
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not isfinite(float(v)) for v in values):
        return False
    o, h, low, close, volume = map(float, values)
    return min(o, h, low, close) > 0 and volume >= 0 and h >= max(o, close) and low <= min(o, close) and h >= low


class MarketFeedService:
    def __init__(self) -> None:
        self.providers = (("gateio", GateIoProvider()), ("binance_us", BinanceProvider()))
        self.errors: dict[str, str] = {}
        self.intelligence_errors: dict[str, str] = {}
        self.last_intelligence_collection = 0.0
        self.last_intelligence_collected_at: str | None = None
        self.intelligence_status: dict[str, str] = {"derivatives": "WAITING", "cross_exchange": "WAITING"}
        self.funding_history_status = "WAITING"
        self.funding_history_rows = 0
        self.ticker_errors: dict[str, str] = {}
        self.ticker_status = "WAITING"
        self.ticker_sources: dict[str, str] = {}
        self.last_ticker_poll = 0.0
        self.last_ticker_collected_at: str | None = None

    async def collect_derivatives_intelligence(self) -> dict[str, Any]:
        from app.market.derivatives import collect as collect_derivatives, write_snapshot as write_derivatives
        from app.market.cross_exchange import collect as collect_cross, write_snapshot as write_cross
        from app.market.funding_history import collect_funding_history, write_funding_history
        results = await asyncio.gather(collect_derivatives(), collect_cross(), return_exceptions=True)
        summary: dict[str, Any] = {}
        for name, result, writer in (
            ("derivatives", results[0], write_derivatives),
            ("cross_exchange", results[1], write_cross),
        ):
            if isinstance(result, Exception):
                self.intelligence_errors[name] = f"{type(result).__name__}: {str(result)[:180]}"
                self.intelligence_status[name] = "FAILED"
                summary[name] = {"status": "FAILED", "error": self.intelligence_errors[name]}
                continue
            try:
                writer(result)
                errors = result.get("errors", {})
                if errors:
                    self.intelligence_errors[name] = f"{len(errors)} partial source errors"
                    self.intelligence_status[name] = "PARTIAL"
                    summary[name] = {"status": "PARTIAL", "records": len(result.get("records", result.get("symbols", []))), "errors": errors}
                else:
                    self.intelligence_errors.pop(name, None)
                    self.intelligence_status[name] = "HEALTHY"
                    summary[name] = {"status": "HEALTHY", "records": len(result.get("records", result.get("symbols", [])))}
            except Exception as exc:
                self.intelligence_errors[name] = f"{type(exc).__name__}: {str(exc)[:180]}"
                self.intelligence_status[name] = "FAILED"
                summary[name] = {"status": "FAILED", "error": self.intelligence_errors[name]}
        try:
            funding_start = _earliest_funding_timestamp()
            funding_payload = await collect_funding_history(from_timestamp=funding_start)
            funding_result = write_funding_history(funding_payload)
            self.funding_history_rows = funding_result["total_rows"]
            self.funding_history_status = "HEALTHY" if not funding_payload.get("errors") and funding_result["total_rows"] else ("PARTIAL" if funding_result["total_rows"] else "FAILED")
            summary["funding_history"] = {"status": self.funding_history_status, **funding_result, "errors": funding_payload.get("errors", {})}
        except Exception as exc:
            self.funding_history_status = "FAILED"
            summary["funding_history"] = {"status": "FAILED", "error": f"{type(exc).__name__}: {str(exc)[:180]}"}
        self.last_intelligence_collection = time.monotonic()
        self.last_intelligence_collected_at = datetime.now(timezone.utc).isoformat()
        return summary

    async def _fetch_ticker(self, symbol: str) -> tuple[Any, str]:
        last_error = "no provider attempted"
        for name, provider in self.providers:
            try:
                ticker = await provider.get_ticker(symbol)
                values = [ticker.price, ticker.price_change_24h, ticker.high_24h, ticker.low_24h, ticker.volume_24h]
                if (ticker.symbol != symbol or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) for v in values)
                    or ticker.price <= 0 or ticker.high_24h <= 0 or ticker.low_24h <= 0
                    or ticker.high_24h < ticker.low_24h or ticker.volume_24h < 0
                    or ticker.timestamp.tzinfo is None or ticker.timestamp.utcoffset() is None):
                    last_error = f"{name}: invalid ticker payload"
                    continue
                return ticker, name
            except Exception as exc:
                last_error = f"{name}: {type(exc).__name__}: {str(exc)[:180]}"
        raise RuntimeError(last_error)

    async def poll_tickers_if_due(self) -> dict[str, Any]:
        now_mono = time.monotonic()
        if now_mono - self.last_ticker_poll < TICKER_POLL_SECONDS:
            return {}
        self.last_ticker_poll = now_mono
        semaphore = asyncio.Semaphore(3)
        async def one(symbol: str):
            async with semaphore:
                try:
                    ticker, source = await self._fetch_ticker(symbol)
                    return symbol, ticker, source, None
                except Exception as exc:
                    return symbol, None, None, str(exc)
        results = await asyncio.gather(*(one(symbol) for symbol in SYMBOLS))
        conn = _connect()
        saved = 0
        try:
            for symbol, ticker, source, error in results:
                if error:
                    self.ticker_errors[symbol] = error
                    continue
                self.ticker_errors.pop(symbol, None)
                self.ticker_sources[symbol] = source
                cursor = conn.execute(
                    """INSERT OR IGNORE INTO market_ticks
                    (symbol, price, price_change_24h, high_24h, low_24h, volume_24h, timestamp)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (ticker.symbol, ticker.price, ticker.price_change_24h, ticker.high_24h,
                     ticker.low_24h, ticker.volume_24h, ticker.timestamp.astimezone(timezone.utc).isoformat()),
                )
                saved += cursor.rowcount
            conn.execute(
                """DELETE FROM market_ticks WHERE id NOT IN (
                    SELECT id FROM market_ticks AS recent
                    WHERE recent.symbol = market_ticks.symbol
                    ORDER BY recent.timestamp DESC LIMIT ?
                )""",
                (MAX_TICKERS_PER_SYMBOL,),
            )
            conn.commit()
        finally:
            conn.close()
        self.ticker_status = "HEALTHY" if not self.ticker_errors else ("PARTIAL" if saved else "FAILED")
        self.last_ticker_collected_at = datetime.now(timezone.utc).isoformat()
        return {"saved": saved, "status": self.ticker_status, "errors": dict(self.ticker_errors)}

    async def _fetch_history(self, symbol: str, timeframe: str) -> tuple[list[Any], str]:
        last_error = "no provider attempted"
        for name, provider in self.providers:
            try:
                rows = await provider.get_historical_candles(symbol, timeframe, HISTORY_LIMIT)
                valid = [row for row in rows if _valid_candle(row, symbol, timeframe)]
                if len(valid) >= 60:
                    return valid, name
                last_error = f"{name}: only {len(valid)} valid closed candles"
            except Exception as exc:
                last_error = f"{name}: {type(exc).__name__}: {str(exc)[:180]}"
        raise RuntimeError(last_error)

    async def _fetch_latest(self, symbol: str, timeframe: str) -> tuple[Any, str]:
        last_error = "no provider attempted"
        for name, provider in self.providers:
            try:
                candle = await provider.get_candle(symbol, timeframe)
                if _valid_candle(candle, symbol, timeframe):
                    return candle, name
                last_error = f"{name}: invalid candle payload"
            except Exception as exc:
                last_error = f"{name}: {type(exc).__name__}: {str(exc)[:180]}"
        raise RuntimeError(last_error)

    @staticmethod
    def _prune(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            DELETE FROM market_candles
            WHERE id NOT IN (
                SELECT id FROM market_candles AS recent
                WHERE recent.symbol = market_candles.symbol
                  AND recent.timeframe = market_candles.timeframe
                ORDER BY recent.timestamp DESC
                LIMIT ?
            )
            """,
            (MAX_CANDLES_PER_PAIR,),
        )

    @staticmethod
    def _insert(conn: sqlite3.Connection, rows: list[Any]) -> int:
        before = conn.total_changes
        conn.executemany("""
            INSERT OR IGNORE INTO market_candles
            (symbol, timeframe, open, high, low, close, volume, timestamp)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, [
            (r.symbol, r.timeframe, r.open, r.high, r.low, r.close, r.volume, r.timestamp.astimezone(timezone.utc).isoformat())
            for r in rows
        ])
        return conn.total_changes - before

    async def warmup(self) -> dict[str, Any]:
        semaphore = asyncio.Semaphore(4)
        async def one(symbol: str, timeframe: str):
            async with semaphore:
                try:
                    rows, source = await self._fetch_history(symbol, timeframe)
                    return symbol, timeframe, rows, source, None
                except Exception as exc:
                    return symbol, timeframe, [], None, str(exc)

        tasks = [one(symbol, timeframe) for symbol in SYMBOLS for timeframe in TIMEFRAMES]
        results = await asyncio.gather(*tasks)
        conn = _connect()
        summary = {}
        try:
            for symbol, timeframe, rows, source, error in results:
                inserted = self._insert(conn, rows) if rows else 0
                key = f"{symbol}:{timeframe}"
                summary[key] = {"fetched": len(rows), "inserted": inserted, "source": source, "error": error}
                if error:
                    self.errors[key] = error
            self._prune(conn)
            conn.commit()
        finally:
            conn.close()
        return summary

    async def poll_once(self) -> dict[str, Any]:
        conn = _connect()
        due: list[tuple[str, str]] = []
        now = time.time()
        try:
            for symbol in SYMBOLS:
                for timeframe in TIMEFRAMES:
                    row = conn.execute(
                        "SELECT timestamp FROM market_candles WHERE symbol=? AND timeframe=? ORDER BY timestamp DESC LIMIT 1",
                        (symbol, timeframe),
                    ).fetchone()
                    latest = None
                    if row:
                        try:
                            latest = int(datetime.fromisoformat(row[0]).timestamp())
                        except (ValueError, TypeError):
                            latest = None
                    if latest is None or _expected_last_open(timeframe, now) > latest:
                        due.append((symbol, timeframe))
        finally:
            conn.close()

        semaphore = asyncio.Semaphore(4)
        async def one(symbol: str, timeframe: str):
            async with semaphore:
                try:
                    candle, source = await self._fetch_latest(symbol, timeframe)
                    return symbol, timeframe, candle, source, None
                except Exception as exc:
                    return symbol, timeframe, None, None, str(exc)

        results = await asyncio.gather(*(one(s, t) for s, t in due)) if due else []
        conn = _connect()
        updates = {}
        try:
            for symbol, timeframe, candle, source, error in results:
                key = f"{symbol}:{timeframe}"
                if error:
                    self.errors[key] = error
                    updates[key] = {"updated": False, "error": error}
                else:
                    inserted = self._insert(conn, [candle])
                    self.errors.pop(key, None)
                    updates[key] = {"updated": bool(inserted), "source": source, "timestamp": candle.timestamp.isoformat()}
            self._prune(conn)
            conn.commit()
        finally:
            conn.close()
        await self.poll_tickers_if_due()
        return updates

    def snapshot(self) -> dict[str, Any]:
        conn = _connect()
        now = datetime.now(timezone.utc)
        try:
            rows = conn.execute("""
                SELECT symbol, timeframe, COUNT(*) AS candles, MAX(timestamp) AS latest
                FROM market_candles GROUP BY symbol, timeframe ORDER BY symbol, timeframe
            """).fetchall()
        finally:
            conn.close()
        pairs = []
        stale = []
        for symbol, timeframe, count, latest in rows:
            try:
                stamp = datetime.fromisoformat(latest)
                age = max(0.0, (now - stamp.astimezone(timezone.utc)).total_seconds())
            except (ValueError, TypeError):
                age = None
            threshold = max(300, _timeframe_seconds(timeframe) * 3)
            item = {"symbol": symbol, "timeframe": timeframe, "candles": count, "latest_at": latest, "age_seconds": age, "stale": age is None or age > threshold}
            pairs.append(item)
            if item["stale"]:
                stale.append(f"{symbol}:{timeframe}")
        healthy_pairs = sum(1 for item in pairs if item["candles"] >= 60 and not item["stale"])
        return {
            "status": "HEALTHY" if len(pairs) == len(SYMBOLS) * len(TIMEFRAMES) and healthy_pairs == len(pairs) and not self.errors else ("PARTIAL" if pairs else "WAITING"),
            "generated_at": now.isoformat(),
            "database": str(DB_PATH),
            "symbols": list(SYMBOLS),
            "timeframes": list(TIMEFRAMES),
            "pairs": pairs,
            "stale_pairs": stale,
            "errors": dict(self.errors),
            "intelligence_errors": dict(self.intelligence_errors),
            "intelligence_status": dict(self.intelligence_status),
            "funding_history_status": self.funding_history_status,
            "funding_history_rows": self.funding_history_rows,
            "intelligence_last_collected_at": self.last_intelligence_collected_at,
            "ticker_status": self.ticker_status,
            "ticker_sources": dict(self.ticker_sources),
            "ticker_errors": dict(self.ticker_errors),
            "ticker_last_collected_at": self.last_ticker_collected_at,
            "ticker_poll_interval_seconds": TICKER_POLL_SECONDS,
            "poll_interval_seconds": POLL_SECONDS,
            "history_limit_per_pair": MAX_CANDLES_PER_PAIR,
            "advisory_only": True,
            "trading_enabled": False,
        }

    async def run(self) -> None:
        log_dir = ROOT / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
            handlers=[RotatingFileHandler(
                log_dir / "market_feed.log",
                maxBytes=5_000_000,
                backupCount=3,
                encoding="utf-8",
            )],
        )
        warm = await self.warmup()
        LOG.info("Historical warmup complete: %s", json.dumps(warm, ensure_ascii=False))
        intelligence = await self.collect_derivatives_intelligence()
        LOG.info("Derivatives/cross-exchange collection: %s", json.dumps(intelligence, ensure_ascii=False))
        while True:
            try:
                updates = await self.poll_once()
                if time.monotonic() - self.last_intelligence_collection >= 300:
                    intelligence = await self.collect_derivatives_intelligence()
                    LOG.info("Scheduled derivatives/cross-exchange refresh: %s", json.dumps(intelligence, ensure_ascii=False))
                status = self.snapshot()
                _write_status(status)
                LOG.info("Feed %s; updated=%d; stale=%d; errors=%d", status["status"], sum(bool(v.get("updated")) for v in updates.values()), len(status["stale_pairs"]), len(status["errors"]))
            except Exception:
                LOG.exception("Market feed polling cycle failed")
            await asyncio.sleep(POLL_SECONDS)


def main() -> None:
    asyncio.run(MarketFeedService().run())


if __name__ == "__main__":
    main()
