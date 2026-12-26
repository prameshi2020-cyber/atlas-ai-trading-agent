"""Read-only Gate.io USDT perpetual derivatives intelligence.

This module never authenticates, submits orders, or imports trading/risk code.
Network access occurs only when the explicit collector CLI is run.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

BASE_URL = "https://api.gateio.ws/api/v4"
DEFAULT_SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
DEFAULT_OUTPUT = Path(__file__).resolve().parents[2] / "data" / "derivatives" / "latest.json"


def _finite(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _contract(symbol: str) -> str:
    value = symbol.strip().upper().replace("/", "").replace("_", "")
    if not re.fullmatch(r"[A-Z0-9]{5,20}", value):
        raise ValueError(f"Invalid symbol: {symbol!r}")
    if value.endswith("USDT") and len(value) > 4:
        return value[:-4] + "_USDT"
    raise ValueError("Only USDT-settled perpetual symbols are supported")


def _first(mapping: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if mapping.get(key) not in (None, ""):
            return mapping[key]
    return None


@dataclass(frozen=True, slots=True)
class DerivativesSnapshot:
    symbol: str
    contract: str
    source: str
    observed_at: str
    stats_timestamp: str | None
    mark_price: float | None
    index_price: float | None
    mark_index_basis_bps: float | None
    funding_rate: float | None
    funding_rate_unit: str
    next_funding_time: str | None
    funding_interval_seconds: int | None
    open_interest_contracts: float | None
    open_interest_usd: float | None
    volume_24h_usd: float | None
    long_liquidations_usd: float | None
    short_liquidations_usd: float | None
    liquidation_imbalance: float | None
    taker_long_short_ratio: float | None
    account_long_short_ratio: float | None
    top_trader_position_ratio: float | None
    top_trader_account_ratio: float | None
    best_bid: float | None
    best_ask: float | None
    spread_bps: float | None
    contract_multiplier: float | None
    bid_depth_usd_10bps: float | None
    ask_depth_usd_10bps: float | None
    book_imbalance: float | None
    data_quality: str
    missing_fields: tuple[str, ...]


def _depth(levels: Any, mid: float, *, bids: bool, contract_multiplier: float | None) -> float | None:
    if not isinstance(levels, list) or mid <= 0 or contract_multiplier is None or contract_multiplier <= 0:
        return None
    total = 0.0
    for level in levels:
        if not isinstance(level, dict):
            continue
        price = _finite(level.get("p", level.get("price")))
        size = _finite(level.get("s", level.get("size")))
        if price is None or size is None or price <= 0 or size <= 0:
            continue
        within = price >= mid * 0.999 if bids else price <= mid * 1.001
        if within:
            # Gate.io book size is expressed in contracts, not base-asset units.
            total += price * size * contract_multiplier
    return total if total > 0 else None


def build_snapshot(symbol: str, ticker: dict[str, Any], stats: dict[str, Any],
                   book: dict[str, Any], *, contract_info: dict[str, Any] | None = None,
                   observed_at: datetime | None = None) -> DerivativesSnapshot:
    contract = _contract(symbol)
    observed = observed_at or datetime.now(timezone.utc)
    if observed.tzinfo is None or observed.utcoffset() is None:
        raise ValueError("observed_at must be timezone-aware")

    stats_epoch = _finite(stats.get("time"))
    stats_timestamp = (
        datetime.fromtimestamp(stats_epoch, tz=timezone.utc).isoformat()
        if stats_epoch is not None and stats_epoch > 0 else None
    )
    mark = _finite(_first(ticker, "mark_price", "markPrice"))
    index = _finite(_first(ticker, "index_price", "indexPrice"))
    basis_bps = ((mark / index) - 1) * 10000 if mark is not None and index is not None and index > 0 else None
    funding = _finite(_first(ticker, "funding_rate", "fundingRate"))
    if funding is None and isinstance(contract_info, dict):
        funding = _finite(contract_info.get("funding_rate"))
    funding_interval_raw = _finite(contract_info.get("funding_interval")) if isinstance(contract_info, dict) else None
    funding_interval = int(funding_interval_raw) if funding_interval_raw is not None and funding_interval_raw > 0 else None
    next_funding_raw = _finite(contract_info.get("funding_next_apply")) if isinstance(contract_info, dict) else None
    next_funding_time = (datetime.fromtimestamp(next_funding_raw, tz=timezone.utc).isoformat()
                         if next_funding_raw is not None and next_funding_raw > 0 else None)
    oi_contracts = _finite(_first(stats, "open_interest", "open_interest_contracts", "total_size"))
    oi_usd = _finite(_first(stats, "open_interest_usd", "open_interest_value"))
    multiplier = _finite(contract_info.get("quanto_multiplier")) if isinstance(contract_info, dict) else None
    volume = _finite(_first(ticker, "volume_24h_usd", "volume_24h", "volume_usd"))
    long_liq = _finite(_first(stats, "long_liq_usd_new", "long_liq_usd", "long_liquidation_usd"))
    short_liq = _finite(_first(stats, "short_liq_usd_new", "short_liq_usd", "short_liquidation_usd"))
    liquidation_imbalance = (
        (long_liq - short_liq) / (long_liq + short_liq)
        if long_liq is not None and short_liq is not None and long_liq + short_liq > 0
        else None
    )
    taker_lsr = _finite(_first(stats, "lsr_taker"))
    account_lsr = _finite(_first(stats, "lsr_account"))
    top_position_lsr = _finite(_first(stats, "top_lsr_size"))
    top_account_lsr = _finite(_first(stats, "top_lsr_account"))
    if oi_usd is None and oi_contracts is not None and mark is not None and multiplier is not None and multiplier > 0:
        oi_usd = oi_contracts * mark * multiplier

    bids = book.get("bids", []) if isinstance(book, dict) else []
    asks = book.get("asks", []) if isinstance(book, dict) else []
    bid = _finite(bids[0].get("p", bids[0].get("price"))) if bids and isinstance(bids[0], dict) else None
    ask = _finite(asks[0].get("p", asks[0].get("price"))) if asks and isinstance(asks[0], dict) else None
    mid = (bid + ask) / 2 if bid and ask and bid > 0 and ask >= bid else None
    spread = ((ask - bid) / mid * 10000) if mid and ask is not None and bid is not None else None
    bid_depth = _depth(bids, mid, bids=True, contract_multiplier=multiplier) if mid else None
    ask_depth = _depth(asks, mid, bids=False, contract_multiplier=multiplier) if mid else None
    imbalance = ((bid_depth - ask_depth) / (bid_depth + ask_depth)
                 if bid_depth is not None and ask_depth is not None and bid_depth + ask_depth > 0 else None)

    values = {
        "stats_timestamp": stats_timestamp,
        "mark_price": mark, "index_price": index, "mark_index_basis_bps": basis_bps,
        "funding_rate": funding,
        "funding_interval_seconds": funding_interval,
        "next_funding_time": next_funding_time,
        "open_interest_contracts": oi_contracts, "open_interest_usd": oi_usd,
        "contract_multiplier": multiplier,
        "volume_24h_usd": volume, "long_liquidations_usd": long_liq,
        "short_liquidations_usd": short_liq, "taker_long_short_ratio": taker_lsr,
        "account_long_short_ratio": account_lsr, "top_trader_position_ratio": top_position_lsr,
        "top_trader_account_ratio": top_account_lsr, "best_bid": bid, "best_ask": ask,
        "spread_bps": spread, "bid_depth_usd_10bps": bid_depth,
        "ask_depth_usd_10bps": ask_depth, "book_imbalance": imbalance,
    }
    missing = tuple(key for key, value in values.items() if value is None)
    return DerivativesSnapshot(
        symbol=symbol.strip().upper(), contract=contract, source="gateio_public_futures",
        observed_at=observed.astimezone(timezone.utc).isoformat(),
        stats_timestamp=stats_timestamp,
        mark_price=mark, index_price=index, mark_index_basis_bps=basis_bps,
        funding_rate=funding,
        funding_rate_unit="fraction_per_funding_interval",
        next_funding_time=next_funding_time,
        funding_interval_seconds=funding_interval,
        open_interest_contracts=oi_contracts, open_interest_usd=oi_usd,
        contract_multiplier=multiplier,
        volume_24h_usd=volume, long_liquidations_usd=long_liq,
        short_liquidations_usd=short_liq, liquidation_imbalance=liquidation_imbalance,
        taker_long_short_ratio=taker_lsr, account_long_short_ratio=account_lsr,
        top_trader_position_ratio=top_position_lsr, top_trader_account_ratio=top_account_lsr,
        best_bid=bid, best_ask=ask, spread_bps=spread,
        bid_depth_usd_10bps=bid_depth, ask_depth_usd_10bps=ask_depth,
        book_imbalance=imbalance, data_quality="PARTIAL" if missing else "COMPLETE",
        missing_fields=missing,
    )


def analyze_snapshot(current: DerivativesSnapshot, *,
                     previous: DerivativesSnapshot | None = None,
                     mark_price_change_pct: float | None = None) -> dict[str, Any]:
    """Explain market structure; never emits a BUY/SELL instruction."""
    flags: list[str] = []
    interpretations: list[str] = []
    oi_contract_change = None
    oi_usd_change = None
    if previous and current.open_interest_contracts is not None and previous.open_interest_contracts is not None and previous.open_interest_contracts > 0:
        oi_contract_change = (current.open_interest_contracts / previous.open_interest_contracts - 1) * 100
    if previous and current.open_interest_usd is not None and previous.open_interest_usd is not None and previous.open_interest_usd > 0:
        oi_usd_change = (current.open_interest_usd / previous.open_interest_usd - 1) * 100
    # Prefer contract-count change for positioning interpretation: USD notional
    # also moves mechanically with price and can overstate new contract exposure.
    oi_change = oi_contract_change if oi_contract_change is not None else oi_usd_change
    if current.mark_index_basis_bps is not None and abs(current.mark_index_basis_bps) >= 10:
        flags.append("MARK_INDEX_BASIS_WIDE")
        interpretations.append("Mark price is materially away from index price; monitor basis and venue-specific mark/index methodology.")
    if current.funding_rate is not None:
        if current.funding_rate >= 0.001:
            flags.append("EXTREME_POSITIVE_FUNDING")
            interpretations.append("Long positions are paying an unusually high funding rate; crowded-long risk may be elevated.")
        elif current.funding_rate <= -0.001:
            flags.append("EXTREME_NEGATIVE_FUNDING")
            interpretations.append("Short positions are paying an unusually high funding rate; crowded-short risk may be elevated.")
    if oi_change is not None and mark_price_change_pct is not None:
        if mark_price_change_pct > 0.5 and oi_change > 2:
            interpretations.append("Price and open interest are rising together: new leveraged exposure may be entering.")
        elif mark_price_change_pct > 0.5 and oi_change < -2:
            interpretations.append("Price is rising while open interest falls: short covering or position reduction may contribute.")
        elif mark_price_change_pct < -0.5 and oi_change > 2:
            interpretations.append("Price is falling while open interest rises: new leveraged exposure may be adding downside pressure.")
        elif mark_price_change_pct < -0.5 and oi_change < -2:
            interpretations.append("Price and open interest are both falling: deleveraging may be underway.")
    if current.spread_bps is not None and current.spread_bps > 8:
        flags.append("WIDE_SPREAD")
    if current.liquidation_imbalance is not None and abs(current.liquidation_imbalance) >= 0.65:
        side = "long" if current.liquidation_imbalance > 0 else "short"
        interpretations.append(
            f"Liquidation prints in the sampled interval are skewed toward {side} liquidations; this is a retrospective flow measure, not a forward signal."
        )
    if current.book_imbalance is not None and abs(current.book_imbalance) >= 0.65:
        flags.append("ONE_SIDED_VISIBLE_BOOK")
        interpretations.append("Visible top-of-book depth is one-sided; displayed liquidity can disappear and is not proof of intent.")
    if current.data_quality != "COMPLETE":
        flags.append("INCOMPLETE_DATA")
    if not interpretations:
        interpretations.append("Insufficient aligned evidence for a market-structure interpretation.")
    return {
        "symbol": current.symbol, "observed_at": current.observed_at,
        "data_quality": current.data_quality, "flags": sorted(set(flags)),
        "open_interest_change_pct": oi_change,
        "open_interest_contracts_change_pct": oi_contract_change,
        "open_interest_usd_change_pct": oi_usd_change,
        "mark_price_change_pct": mark_price_change_pct,
        "interpretations": interpretations,
        "trade_instruction": None,
        "disclaimer": "Advisory context only; funding/OI/order-book signals are noisy and non-predictive.",
    }


async def fetch_symbol(client: httpx.AsyncClient, symbol: str) -> DerivativesSnapshot:
    contract = _contract(symbol)
    async def get(path: str, **params: Any) -> Any:
        response = await client.get(path, params=params)
        response.raise_for_status()
        return response.json()
    ticker, stats, book, contract_info = await asyncio.gather(
        get("/futures/usdt/tickers", contract=contract),
        get("/futures/usdt/contract_stats", contract=contract, interval="5m", limit=1),
        get("/futures/usdt/order_book", contract=contract, limit=20),
        get(f"/futures/usdt/contracts/{contract}"),
    )
    if isinstance(ticker, list):
        ticker = ticker[0] if ticker else {}
    if isinstance(stats, list):
        stats = stats[-1] if stats else {}
    if not all(isinstance(item, dict) for item in (ticker, stats, book, contract_info)):
        raise ValueError(f"Malformed derivatives response for {symbol}")
    return build_snapshot(symbol, ticker, stats, book, contract_info=contract_info)


async def collect(symbols: tuple[str, ...] = DEFAULT_SYMBOLS) -> dict[str, Any]:
    headers = {"Accept": "application/json", "User-Agent": "ATLAS-Research/1.0"}
    async with httpx.AsyncClient(base_url=BASE_URL, headers=headers, timeout=12.0) as client:
        results = await asyncio.gather(*(fetch_symbol(client, s) for s in symbols), return_exceptions=True)
    records, errors = [], {}
    for symbol, result in zip(symbols, results):
        if isinstance(result, Exception):
            errors[symbol] = f"{type(result).__name__}: {str(result)[:180]}"
        else:
            records.append(asdict(result))
    return {
        "schema_version": 1, "generated_at": datetime.now(timezone.utc).isoformat(),
        "provider": "Gate.io public futures REST", "mode": "read_only",
        "records": records, "errors": errors,
    }


def write_snapshot(payload: dict[str, Any], path: str | Path = DEFAULT_OUTPUT) -> Path:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Preserve the immediately preceding observation for same-symbol deltas.
    try:
        prior = json.loads(destination.read_text(encoding="utf-8"))
        prior_records = prior.get("records", []) if isinstance(prior, dict) else []
        if isinstance(prior_records, list):
            payload = dict(payload)
            payload["previous_records"] = [
                item for item in prior_records if isinstance(item, dict)
            ]
    except (OSError, json.JSONDecodeError):
        payload = dict(payload)
        payload.setdefault("previous_records", [])
    encoded = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
    fd, temporary = tempfile.mkstemp(prefix=".derivatives-", suffix=".tmp", dir=destination.parent)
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
    parser = argparse.ArgumentParser(description="Collect public derivatives market data (read-only).")
    parser.add_argument("--symbols", nargs="+", default=list(DEFAULT_SYMBOLS))
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    payload = asyncio.run(collect(tuple(args.symbols)))
    write_snapshot(payload, args.output)
    print(json.dumps({"output": str(args.output), "records": len(payload["records"]),
                      "errors": payload["errors"]}, indent=2))
    return 0 if payload["records"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
