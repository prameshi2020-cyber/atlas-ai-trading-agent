"""Read-only cross-exchange USDT perpetual market comparison.

Queries public market endpoints only. No account endpoints, credentials, or orders.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import tempfile
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any

import httpx

from app.market.derivatives import DEFAULT_SYMBOLS, fetch_symbol as fetch_gate_symbol

DEFAULT_OUTPUT = Path(__file__).resolve().parents[2] / "data" / "derivatives" / "cross_exchange.json"
BINANCE = "https://fapi.binance.com"
BYBIT = "https://api.bybit.com"
OKX = "https://www.okx.com"


def _num(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _okx_inst(symbol: str) -> str:
    return symbol[:-4] + "-USDT-SWAP"


def _timestamp_ms(value: Any) -> int | None:
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return int(value)
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is not None and stamp.utcoffset() is not None:
                return int(stamp.timestamp() * 1000)
        except (ValueError, OverflowError):
            return None
    return None


async def _json(client: httpx.AsyncClient, url: str, **params: Any) -> Any:
    response = await client.get(url, params=params)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("Unexpected response shape")
    return payload


async def _fetch_binance(client: httpx.AsyncClient, symbol: str) -> dict[str, Any]:
    premium, oi, ticker = await asyncio.gather(
        _json(client, f"{BINANCE}/fapi/v1/premiumIndex", symbol=symbol),
        _json(client, f"{BINANCE}/fapi/v1/openInterest", symbol=symbol),
        _json(client, f"{BINANCE}/fapi/v1/ticker/24hr", symbol=symbol),
    )
    mark = _num(premium.get("markPrice"))
    oi_contracts = _num(oi.get("openInterest"))
    return {
        "exchange": "Binance", "symbol": symbol, "last_price": _num(ticker.get("lastPrice")),
        "mark_price": mark, "index_price": _num(premium.get("indexPrice")),
        "funding_rate": _num(premium.get("lastFundingRate")),
        "funding_interval_hours": None,
        "next_funding_time": premium.get("nextFundingTime"),
        "open_interest_contracts": oi_contracts,
        "open_interest_usd": oi_contracts * mark if oi_contracts is not None and mark is not None else None,
        "volume_24h_usd": _num(ticker.get("quoteVolume")),
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "source_timestamp_ms": oi.get("time"),
    }


async def _fetch_bybit(client: httpx.AsyncClient, symbol: str) -> dict[str, Any]:
    ticker_payload, oi_payload = await asyncio.gather(
        _json(client, f"{BYBIT}/v5/market/tickers", category="linear", symbol=symbol),
        _json(client, f"{BYBIT}/v5/market/open-interest", category="linear", symbol=symbol, intervalTime="5min", limit=1),
    )
    if ticker_payload.get("retCode") != 0 or oi_payload.get("retCode") != 0:
        raise ValueError("Bybit returned a non-zero retCode")
    tickers = ticker_payload.get("result", {}).get("list", [])
    oi_rows = oi_payload.get("result", {}).get("list", [])
    if not tickers or not oi_rows:
        raise ValueError("Bybit returned no ticker/open-interest row")
    ticker, oi_row = tickers[0], oi_rows[0]
    oi_contracts = _num(oi_row.get("openInterest"))
    return {
        "exchange": "Bybit", "symbol": symbol, "last_price": _num(ticker.get("lastPrice")),
        "mark_price": _num(ticker.get("markPrice")), "index_price": _num(ticker.get("indexPrice")),
        "funding_rate": _num(ticker.get("fundingRate")),
        "funding_interval_hours": _num(ticker.get("fundingIntervalHour")),
        "next_funding_time": ticker.get("nextFundingTime"),
        "open_interest_contracts": oi_contracts,
        "open_interest_usd": _num(ticker.get("openInterestValue")),
        "volume_24h_usd": _num(ticker.get("turnover24h")),
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "source_timestamp_ms": oi_row.get("timestamp"),
    }


async def _fetch_okx(client: httpx.AsyncClient, symbol: str) -> dict[str, Any]:
    inst = _okx_inst(symbol)
    ticker_payload, mark_payload, funding_payload, oi_payload = await asyncio.gather(
        _json(client, f"{OKX}/api/v5/market/ticker", instId=inst),
        _json(client, f"{OKX}/api/v5/public/mark-price", instType="SWAP", instId=inst),
        _json(client, f"{OKX}/api/v5/public/funding-rate", instId=inst),
        _json(client, f"{OKX}/api/v5/public/open-interest", instType="SWAP", instId=inst),
    )
    ticker_rows = ticker_payload.get("data", [])
    mark_rows = mark_payload.get("data", [])
    funding_rows = funding_payload.get("data", [])
    oi_rows = oi_payload.get("data", [])
    if not ticker_rows or not mark_rows or not funding_rows or not oi_rows:
        raise ValueError("OKX returned incomplete ticker/mark/funding/open-interest data")
    ticker, mark, funding, oi = ticker_rows[0], mark_rows[0], funding_rows[0], oi_rows[0]
    return {
        "exchange": "OKX", "symbol": symbol, "last_price": _num(ticker.get("last")),
        "mark_price": _num(mark.get("markPx")), "index_price": None,
        "funding_rate": _num(funding.get("fundingRate")),
        "funding_interval_hours": None,
        "next_funding_time": funding.get("fundingTime"),
        "open_interest_contracts": _num(oi.get("oi")),
        "open_interest_usd": _num(oi.get("oiUsd")),
        "volume_24h_usd": None,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "source_timestamp_ms": oi.get("ts") or ticker.get("ts"),
    }


async def collect(symbols: tuple[str, ...] = DEFAULT_SYMBOLS) -> dict[str, Any]:
    headers = {"Accept": "application/json", "User-Agent": "ATLAS-Research/1.0"}
    async with (
        httpx.AsyncClient(headers=headers, timeout=12.0) as client,
        httpx.AsyncClient(base_url="https://api.gateio.ws/api/v4", headers=headers, timeout=12.0) as gate_client,
    ):
        jobs = []
        for symbol in symbols:
            jobs.extend([
                (symbol, "Gate.io", fetch_gate_symbol(gate_client, symbol)),
                (symbol, "Binance", _fetch_binance(client, symbol)),
                (symbol, "Bybit", _fetch_bybit(client, symbol)),
                (symbol, "OKX", _fetch_okx(client, symbol)),
            ])
        results = await asyncio.gather(*(job for _, _, job in jobs), return_exceptions=True)

    by_symbol: dict[str, list[dict[str, Any]]] = {symbol: [] for symbol in symbols}
    errors: dict[str, str] = {}
    for (symbol, exchange, _), result in zip(jobs, results):
        if isinstance(result, Exception):
            errors[f"{symbol}:{exchange}"] = f"{type(result).__name__}: {str(result)[:180]}"
            continue
        if exchange == "Gate.io":
            raw = asdict(result)
            row = {
                "exchange": "Gate.io", "symbol": symbol,
                "last_price": None, "mark_price": raw.get("mark_price"),
                "index_price": raw.get("index_price"), "funding_rate": raw.get("funding_rate"),
                "funding_interval_hours": None, "next_funding_time": raw.get("next_funding_time"),
                "open_interest_contracts": raw.get("open_interest_contracts"),
                "open_interest_usd": raw.get("open_interest_usd"),
                "volume_24h_usd": raw.get("volume_24h_usd"),
                "observed_at": raw.get("observed_at"), "source_timestamp_ms": _timestamp_ms(raw.get("stats_timestamp")),
            }
        else:
            row = result
        by_symbol[symbol].append(row)

    summaries = []
    for symbol, rows in by_symbol.items():
        # Prefer mark price for a more consistent perpetual reference across venues;
        # fall back to last trade only where a venue cannot supply a mark.
        valid_prices = [r["mark_price"] if r["mark_price"] is not None else r["last_price"] for r in rows if (r["mark_price"] is not None or r["last_price"] is not None)]
        price_median = median(valid_prices) if valid_prices else None
        deviations = [abs(p / price_median - 1) * 10000 for p in valid_prices] if price_median else []
        funding_values = [r["funding_rate"] for r in rows if r["funding_rate"] is not None]
        oi_values = [r["open_interest_usd"] for r in rows if r["open_interest_usd"] is not None]
        summaries.append({
            "symbol": symbol, "exchange_count": len(rows),
            "price_reference_method": "mark_price_preferred_then_last_trade",
            "median_reference_price": price_median,
            "max_price_deviation_bps": max(deviations) if deviations else None,
            "funding_min": min(funding_values) if funding_values else None,
            "funding_max": max(funding_values) if funding_values else None,
            "oi_reported_usd_sum": sum(oi_values) if oi_values else None,
            "oi_reporting_venues": len(oi_values),
            "venues": rows,
        })
    return {
        "schema_version": 1, "generated_at": datetime.now(timezone.utc).isoformat(),
        "provider": "Gate.io + Binance + Bybit + OKX public perpetual APIs",
        "mode": "read_only", "symbols": summaries, "errors": errors,
    }


def write_snapshot(payload: dict[str, Any], path: str | Path = DEFAULT_OUTPUT) -> Path:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
    fd, temporary = tempfile.mkstemp(prefix=".cross-exchange-", suffix=".tmp", dir=destination.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return destination


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Collect public cross-exchange perpetual metrics.")
    parser.add_argument("--symbols", nargs="+", default=list(DEFAULT_SYMBOLS))
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    payload = asyncio.run(collect(tuple(args.symbols)))
    write_snapshot(payload, args.output)
    print(json.dumps({"output": str(args.output), "symbols": len(payload["symbols"]),
                      "venues": sum(item["exchange_count"] for item in payload["symbols"]),
                      "errors": payload["errors"]}, indent=2))
    return 0 if any(item["exchange_count"] for item in payload["symbols"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
