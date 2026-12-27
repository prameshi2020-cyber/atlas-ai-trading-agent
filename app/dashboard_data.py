"""Read-only dashboard queries against the local ATLAS SQLite database."""

from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.database.connection import DATABASE_PATH
from app.config.settings import SUPPORTED_TIMEFRAMES


_SYMBOL = re.compile(r"^[A-Z0-9._-]{1,32}$")
_TIMEFRAMES = frozenset(SUPPORTED_TIMEFRAMES)
MARKET_FEED_DATABASE_PATH = Path(__file__).resolve().parents[1] / "data" / "market_feed.sqlite"


def _timeframe_freshness_seconds(timeframe: str) -> int:
    unit, amount = timeframe[-1], int(timeframe[:-1])
    return max(300, amount * {"m": 60, "h": 3600, "d": 86400}[unit] * 3)
MARKET_DATA_MAX_AGE_SECONDS = 300


def _connect_readonly(path: str | Path = DATABASE_PATH) -> sqlite3.Connection | None:
    database = Path(path)
    if not database.is_file():
        return None
    connection = sqlite3.connect(
        f"file:{database.resolve().as_posix()}?mode=ro",
        uri=True,
        timeout=2.0,
    )
    connection.row_factory = sqlite3.Row
    return connection


def _tables(connection: sqlite3.Connection) -> set[str]:
    return {
        row["name"]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _age_seconds(timestamp: Any) -> float | None:
    if not isinstance(timestamp, str) or not timestamp.strip():
        return None
    try:
        parsed = datetime.fromisoformat(timestamp)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return max(0.0, (datetime.now(timezone.utc) - parsed.astimezone(timezone.utc)).total_seconds())
    except (ValueError, OverflowError):
        return None


def _is_stale(timestamp: Any) -> bool:
    age = _age_seconds(timestamp)
    return age is None or age > MARKET_DATA_MAX_AGE_SECONDS


def read_market_symbols(
    database_path: str | Path = DATABASE_PATH,
) -> dict[str, Any]:
    connection = _connect_readonly(database_path)
    symbols: set[str] = set()
    timeframes: set[str] = set()
    try:
        if connection is not None and "market_candles" in _tables(connection):
            rows = connection.execute(
                "SELECT DISTINCT symbol, timeframe FROM market_candles"
            ).fetchall()
            symbols.update(row["symbol"] for row in rows)
            timeframes.update(row["timeframe"] for row in rows)
    finally:
        if connection is not None:
            connection.close()

    if Path(database_path).resolve() == DATABASE_PATH.resolve() and MARKET_FEED_DATABASE_PATH.is_file():
        feed = _connect_readonly(MARKET_FEED_DATABASE_PATH)
        if feed is not None:
            try:
                if "market_candles" in _tables(feed):
                    rows = feed.execute(
                        "SELECT DISTINCT symbol, timeframe FROM market_candles"
                    ).fetchall()
                    symbols.update(row["symbol"] for row in rows)
                    timeframes.update(row["timeframe"] for row in rows)
            finally:
                feed.close()

    ordered_timeframes = sorted(
        timeframes,
        key=lambda value: SUPPORTED_TIMEFRAMES.index(value) if value in _TIMEFRAMES else len(SUPPORTED_TIMEFRAMES),
    )
    return {
        "symbols": sorted(symbols),
        "timeframes": ordered_timeframes,
        "available": bool(symbols and timeframes),
        "sources": ["primary_database", "market_feed"] if MARKET_FEED_DATABASE_PATH.is_file() else ["primary_database"],
    }


def read_market_candles(
    *,
    symbol: str,
    timeframe: str,
    limit: int = 120,
    database_path: str | Path = DATABASE_PATH,
) -> dict[str, Any]:
    normalized_symbol = symbol.strip().upper()
    normalized_timeframe = timeframe.strip().lower()
    if not _SYMBOL.fullmatch(normalized_symbol):
        raise ValueError("invalid symbol")
    if normalized_timeframe not in _TIMEFRAMES:
        raise ValueError("unsupported timeframe")
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("limit must be an integer")
    limit = min(500, max(10, limit))

    def load_from(path: str | Path) -> list[dict[str, Any]]:
        db = _connect_readonly(path)
        if db is None:
            return []
        try:
            if "market_candles" not in _tables(db):
                return []
            rows = db.execute(
                """
                SELECT timestamp, open, high, low, close, volume
                FROM market_candles
                WHERE symbol = ? AND timeframe = ?
                ORDER BY timestamp DESC LIMIT ?
                """,
                (normalized_symbol, normalized_timeframe, limit),
            ).fetchall()
            return [
                {
                    "timestamp": row["timestamp"],
                    "open": _number(row["open"]),
                    "high": _number(row["high"]),
                    "low": _number(row["low"]),
                    "close": _number(row["close"]),
                    "volume": _number(row["volume"]),
                }
                for row in reversed(rows)
            ]
        finally:
            db.close()

    candles = load_from(database_path)
    source = "primary_database"
    if Path(database_path).resolve() == DATABASE_PATH.resolve() and MARKET_FEED_DATABASE_PATH.is_file():
        feed_candles = load_from(MARKET_FEED_DATABASE_PATH)
        feed_age = _age_seconds(feed_candles[-1]["timestamp"]) if feed_candles else None
        freshness_limit = _timeframe_freshness_seconds(normalized_timeframe)
        if feed_candles and feed_age is not None and feed_age <= freshness_limit:
            candles = feed_candles
            source = "market_feed"

    latest_timestamp = candles[-1]["timestamp"] if candles else None
    age = _age_seconds(latest_timestamp)
    freshness_limit = _timeframe_freshness_seconds(normalized_timeframe)
    return {
        "symbol": normalized_symbol,
        "timeframe": normalized_timeframe,
        "candles": candles,
        "count": len(candles),
        "available": bool(candles),
        "latest_age_seconds": age,
        "stale": age is None or age > freshness_limit if candles else False,
        "freshness_threshold_seconds": freshness_limit,
        "source": source,
    }


def read_paper_portfolio(
    database_path: str | Path = DATABASE_PATH,
) -> dict[str, Any]:
    connection = _connect_readonly(database_path)
    if connection is None:
        return {"status": "NOT_INITIALIZED", "positions": []}
    try:
        tables = _tables(connection)
        if not {"paper_account", "paper_positions"}.issubset(tables):
            return {"status": "NOT_INITIALIZED", "positions": []}

        account = connection.execute(
            "SELECT cash FROM paper_account WHERE id = 1"
        ).fetchone()
        if account is None:
            return {"status": "NOT_INITIALIZED", "positions": []}

        cash = _number(account["cash"])
        if cash is None:
            return {
                "status": "INVALID",
                "cash": None,
                "equity": None,
                "positions": [],
            }

        raw_positions = connection.execute(
            "SELECT symbol, quantity FROM paper_positions ORDER BY symbol"
        ).fetchall()
        positions: list[dict[str, Any]] = []
        missing_prices: list[str] = []
        stale_symbols: list[str] = []
        marked_value = 0.0

        for row in raw_positions:
            symbol = row["symbol"]
            quantity = _number(row["quantity"])
            if quantity is None:
                positions.append({
                    "symbol": symbol,
                    "quantity": None,
                    "mark_price": None,
                    "market_value": None,
                    "price_timestamp": None,
                })
                missing_prices.append(symbol)
                continue

            mark = None
            price_timestamp = None
            if "market_ticks" in tables:
                price_row = connection.execute(
                    """
                    SELECT price, timestamp
                    FROM market_ticks
                    WHERE symbol = ?
                    ORDER BY timestamp DESC, id DESC
                    LIMIT 1
                    """,
                    (symbol,),
                ).fetchone()
                if price_row is not None:
                    mark = _number(price_row["price"])
                    price_timestamp = price_row["timestamp"]

            if mark is None and "market_candles" in tables:
                price_row = connection.execute(
                    """
                    SELECT close, timestamp
                    FROM market_candles
                    WHERE symbol = ?
                    ORDER BY timestamp DESC, id DESC
                    LIMIT 1
                    """,
                    (symbol,),
                ).fetchone()
                if price_row is not None:
                    mark = _number(price_row["close"])
                    price_timestamp = price_row["timestamp"]

            market_value = quantity * mark if mark is not None else None
            age = _age_seconds(price_timestamp)
            mark_stale = mark is not None and _is_stale(price_timestamp)
            if market_value is None or not math.isfinite(market_value):
                missing_prices.append(symbol)
            else:
                marked_value += market_value
            if mark_stale:
                stale_symbols.append(symbol)

            positions.append({
                "symbol": symbol,
                "quantity": quantity,
                "mark_price": mark,
                "market_value": market_value,
                "price_timestamp": price_timestamp,
                "mark_age_seconds": age,
                "mark_stale": mark_stale,
            })

        equity = cash + marked_value if not missing_prices else None
        if equity is not None and not math.isfinite(equity):
            equity = None

        status = (
            "PARTIAL" if missing_prices
            else ("STALE" if stale_symbols else "HEALTHY")
        )
        note = None
        if missing_prices:
            note = "Equity unavailable until every open position has a valid local mark price."
        elif stale_symbols:
            note = (
                "Last stored equity is based on stale marks for: "
                + ", ".join(sorted(set(stale_symbols)))
                + ". It is not a current valuation."
            )
        return {
            "status": status,
            "cash": cash,
            "marked_position_value": marked_value,
            "equity": equity,
            "equity_is_stale": bool(stale_symbols),
            "positions": positions,
            "missing_prices": sorted(set(missing_prices)),
            "stale_symbols": sorted(set(stale_symbols)),
            "position_count": len(positions),
            "valuation_note": note,
            "freshness_threshold_seconds": MARKET_DATA_MAX_AGE_SECONDS,
        }
    finally:
        connection.close()


def read_market_overview(
    database_path: str | Path = DATABASE_PATH,
) -> dict[str, Any]:
    """Return the freshest locally stored ticker per symbol, preferring the isolated feed."""
    latest: dict[str, dict[str, Any]] = {}

    def collect(path: str | Path, source: str) -> None:
        connection = _connect_readonly(path)
        if connection is None:
            return
        try:
            if "market_ticks" not in _tables(connection):
                return
            rows = connection.execute(
                """
                SELECT tick.symbol, tick.price, tick.price_change_24h,
                       tick.high_24h, tick.low_24h, tick.volume_24h, tick.timestamp
                FROM market_ticks AS tick
                WHERE tick.id = (
                    SELECT current.id FROM market_ticks AS current
                    WHERE current.symbol = tick.symbol
                    ORDER BY current.timestamp DESC, current.id DESC LIMIT 1
                )
                ORDER BY tick.symbol
                """
            ).fetchall()
            for row in rows:
                item = {
                    "symbol": row["symbol"],
                    "price": _number(row["price"]),
                    "change_24h": _number(row["price_change_24h"]),
                    "high_24h": _number(row["high_24h"]),
                    "low_24h": _number(row["low_24h"]),
                    "volume_24h": _number(row["volume_24h"]),
                    "timestamp": row["timestamp"],
                    "age_seconds": _age_seconds(row["timestamp"]),
                    "stale": _is_stale(row["timestamp"]),
                    "source": source,
                }
                prior = latest.get(item["symbol"])
                if prior is None:
                    latest[item["symbol"]] = item
                else:
                    try:
                        candidate_time = datetime.fromisoformat(item["timestamp"])
                        prior_time = datetime.fromisoformat(prior["timestamp"])
                        if candidate_time > prior_time:
                            latest[item["symbol"]] = item
                    except (ValueError, TypeError):
                        if item["source"] == "market_feed":
                            latest[item["symbol"]] = item
        finally:
            connection.close()

    collect(database_path, "primary_database")
    if Path(database_path).resolve() == DATABASE_PATH.resolve() and MARKET_FEED_DATABASE_PATH.is_file():
        collect(MARKET_FEED_DATABASE_PATH, "market_feed")

    symbols = [latest[key] for key in sorted(latest)]
    stale = any(item["stale"] for item in symbols)
    return {
        "available": bool(symbols),
        "status": "STALE" if stale else ("HEALTHY" if symbols else "WAITING"),
        "symbols": symbols,
        "freshness_threshold_seconds": MARKET_DATA_MAX_AGE_SECONDS,
    }


def read_risk_strategy_overview(
    database_path: str | Path = DATABASE_PATH,
) -> dict[str, Any]:
    """Read-only risk state, recent journal outcomes, and intent history."""
    from app.config.settings import settings

    connection = _connect_readonly(database_path)
    if connection is None:
        return {"status": "NOT_INITIALIZED", "available": False}
    try:
        tables = _tables(connection)
        if "risk_state" not in tables:
            return {"status": "NOT_INITIALIZED", "available": False}

        state_row = connection.execute(
            "SELECT equity_peak, day_start_equity, realized_daily_pnl, "
            "concurrent_positions, current_day, halted, halt_reason, last_known_equity "
            "FROM risk_state WHERE id = 1"
        ).fetchone()
        if state_row is None:
            return {"status": "NOT_INITIALIZED", "available": False}

        state = dict(state_row)
        peak = _number(state.get("equity_peak"))
        day_start = _number(state.get("day_start_equity"))
        daily_pnl = _number(state.get("realized_daily_pnl"))
        last_equity = _number(state.get("last_known_equity"))
        concurrent = int(state.get("concurrent_positions") or 0)
        halted = bool(state.get("halted"))

        drawdown_pct = (
            max(0.0, (peak - last_equity) / peak * 100.0)
            if peak is not None and peak > 0 and last_equity is not None
            else None
        )
        daily_loss_pct = (
            -daily_pnl / day_start * 100.0
            if daily_pnl is not None and day_start is not None and day_start > 0
            else None
        )

        open_positions: list[dict[str, Any]] = []
        if "positions" in tables:
            open_positions = [dict(row) for row in connection.execute(
                "SELECT symbol, side, quantity, entry_price, entry_time, stop_price "
                "FROM positions ORDER BY symbol"
            ).fetchall()]
        actual_open = len(open_positions)
        count_mismatch = actual_open != concurrent

        activity_timestamps: list[str] = []
        if "trade_journal" in tables:
            row = connection.execute("SELECT MAX(exit_time) AS ts FROM trade_journal").fetchone()
            if row and row["ts"]:
                activity_timestamps.append(str(row["ts"]))
        if "positions" in tables:
            row = connection.execute("SELECT MAX(entry_time) AS ts FROM positions").fetchone()
            if row and row["ts"]:
                activity_timestamps.append(str(row["ts"]))
        if "pending_intents" in tables:
            row = connection.execute(
                "SELECT MAX(COALESCE(updated_at, created_at)) AS ts FROM pending_intents"
            ).fetchone()
            if row and row["ts"]:
                activity_timestamps.append(str(row["ts"]))
        last_activity = max(activity_timestamps) if activity_timestamps else None
        activity_age = _age_seconds(last_activity)

        current_day = state.get("current_day")
        day_age = None
        if isinstance(current_day, str) and current_day:
            try:
                day_start_ts = datetime.fromisoformat(current_day + "T00:00:00+00:00")
                day_age = max(0.0, (datetime.now(timezone.utc) - day_start_ts).total_seconds())
            except ValueError:
                day_age = None

        stale_reasons: list[str] = []
        if day_age is None or day_age > 86_400:
            stale_reasons.append("risk state trading day is missing or older than 24 hours")
        if activity_age is None or activity_age > 86_400:
            stale_reasons.append("latest journal/position/intent activity is missing or older than 24 hours")
        if count_mismatch:
            stale_reasons.append(
                f"risk position counter ({concurrent}) differs from open positions ({actual_open})"
            )

        recent_trades: list[dict[str, Any]] = []
        if "trade_journal" in tables:
            recent_trades = [dict(row) for row in connection.execute(
                "SELECT symbol, side, pnl, fee, exit_reason, exit_time "
                "FROM trade_journal ORDER BY exit_time DESC, id DESC LIMIT 30"
            ).fetchall()]
        wins = sum(1 for trade in recent_trades if (_number(trade.get("pnl")) or 0.0) > 0)
        losses = sum(1 for trade in recent_trades if (_number(trade.get("pnl")) or 0.0) < 0)
        pnl_values = [_number(trade.get("pnl")) for trade in recent_trades]
        journal_pnl = sum(value for value in pnl_values if value is not None)
        journal_fees = sum((_number(trade.get("fee")) or 0.0) for trade in recent_trades)
        losing_streak = 0
        for trade in recent_trades:
            value = _number(trade.get("pnl"))
            if value is None or value >= 0:
                break
            losing_streak += 1

        intents: list[dict[str, Any]] = []
        intent_counts: dict[str, int] = {}
        if "pending_intents" in tables:
            intents = [dict(row) for row in connection.execute(
                "SELECT symbol, side, status, decision_timestamp, created_at, "
                "COALESCE(updated_at, created_at) AS updated_at, reason "
                "FROM pending_intents ORDER BY created_at DESC LIMIT 12"
            ).fetchall()]
            for row in connection.execute(
                "SELECT status, COUNT(*) AS count FROM pending_intents GROUP BY status"
            ).fetchall():
                intent_counts[str(row["status"])] = int(row["count"])

        config = {
            "risk_per_trade_pct": float(settings.risk_per_trade) * 100.0,
            "daily_loss_limit_pct": float(settings.daily_loss_limit_pct) * 100.0,
            "max_drawdown_pct": float(settings.max_drawdown_pct) * 100.0,
            "max_concurrent_positions": int(settings.max_concurrent_positions),
        }
        status = "STALE" if stale_reasons else ("HALTED" if halted else "HEALTHY")
        return {
            "available": True,
            "status": status,
            "halted": halted,
            "halt_reason": state.get("halt_reason"),
            "current_day": current_day,
            "risk_day_age_seconds": day_age,
            "last_activity_at": last_activity,
            "last_activity_age_seconds": activity_age,
            "stale_reasons": stale_reasons,
            "equity_peak": peak,
            "last_known_equity": last_equity,
            "drawdown_pct": drawdown_pct,
            "day_start_equity": day_start,
            "realized_daily_pnl": daily_pnl,
            "daily_loss_pct": daily_loss_pct,
            "risk_concurrent_positions": concurrent,
            "open_positions_count": actual_open,
            "position_count_mismatch": count_mismatch,
            "open_positions": open_positions,
            "config": config,
            "journal_30": {
                "trades": len(recent_trades),
                "wins": wins,
                "losses": losses,
                "win_rate_pct": (wins / len(recent_trades) * 100.0) if recent_trades else None,
                "recorded_pnl": journal_pnl,
                "recorded_fees": journal_fees,
                "current_losing_streak": losing_streak,
            },
            "recent_trades": recent_trades[:12],
            "intent_counts": intent_counts,
            "recent_intents": intents,
        }
    finally:
        connection.close()


RESEARCH_REPORT_MAX_AGE_SECONDS = 24 * 60 * 60
RESEARCH_REPORT_PATH = Path(__file__).resolve().parents[1] / "reports" / "latest_research" / "pipeline_summary.json"


def read_research_status(report_path: str | Path = RESEARCH_REPORT_PATH, *, max_age_seconds: int = RESEARCH_REPORT_MAX_AGE_SECONDS) -> dict[str, Any]:
    """Read the latest offline research artifact and expose its freshness."""
    if isinstance(max_age_seconds, bool) or not isinstance(max_age_seconds, int) or max_age_seconds <= 0:
        raise ValueError("max_age_seconds must be a positive integer")
    unavailable = {
        "available": False, "status": "NOT_AVAILABLE", "advisory_only": True,
        "generated_at": None, "age_seconds": None,
        "freshness_threshold_seconds": max_age_seconds,
        "portfolio_risk_posture": None, "news_items": None, "assets": [],
        "warnings": ["No research pipeline report is available."],
    }
    path = Path(report_path)
    if not path.is_file():
        return unavailable
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return dict(unavailable, status="INVALID", warnings=["Research report could not be read as valid JSON."])
    if not isinstance(payload, dict) or payload.get("advisory_only") is not True:
        return dict(unavailable, status="INVALID", warnings=["Research report is malformed or lacks the advisory-only marker."])
    raw_timestamp = payload.get("generated_at")
    try:
        generated = datetime.fromisoformat(raw_timestamp) if isinstance(raw_timestamp, str) else None
        if generated is None or generated.tzinfo is None or generated.utcoffset() is None:
            raise ValueError("timezone-aware timestamp required")
    except (ValueError, OverflowError):
        return dict(unavailable, status="INVALID", warnings=["Research report timestamp is invalid or timezone-naive."])
    age = (datetime.now(timezone.utc) - generated.astimezone(timezone.utc)).total_seconds()
    status = "HEALTHY"
    warnings: list[str] = []
    if age < -300:
        status = "STALE"
        warnings.append("Research report timestamp is more than five minutes in the future; check system clock.")
    elif age > max_age_seconds:
        status = "STALE"
        warnings.append(f"Research report is older than {max_age_seconds // 3600} hours.")
    elif age < 0:
        warnings.append("Research report timestamp is slightly in the future.")
    tournament, briefing = payload.get("tournament"), payload.get("briefing")
    if not isinstance(tournament, dict) or not isinstance(briefing, dict):
        return dict(unavailable, status="INVALID", generated_at=generated.isoformat(), warnings=["Research report is missing tournament or briefing data."])
    summaries = tournament.get("summaries")
    market_report = briefing.get("market_report")
    market_rows = market_report.get("rows", []) if isinstance(market_report, dict) else []
    if not isinstance(summaries, list) or not isinstance(market_rows, list):
        return dict(unavailable, status="INVALID", generated_at=generated.isoformat(), warnings=["Research report contains malformed asset summaries."])
    market_by_symbol = {str(row.get("symbol", "")).upper(): row for row in market_rows if isinstance(row, dict) and row.get("symbol")}
    assets: list[dict[str, Any]] = []
    for item in summaries[:50]:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol", "")).upper()[:32]
        if not symbol:
            continue
        market = market_by_symbol.get(symbol, {})
        reasons = item.get("rejection_reasons", [])
        assets.append({
            "symbol": symbol, "timeframe": str(item.get("timeframe", ""))[:12],
            "selected_candidate_id": str(item.get("selected_candidate_id") or "NONE")[:100],
            "approved_candidate_count": item.get("approved_candidate_count") if isinstance(item.get("approved_candidate_count"), int) else None,
            "total_candidates": item.get("total_candidates") if isinstance(item.get("total_candidates"), int) else None,
            "best_oos_return_pct": _number(item.get("best_oos_return_pct")),
            "best_oos_sharpe": _number(item.get("best_oos_sharpe")),
            "best_oos_max_drawdown_pct": _number(item.get("best_oos_max_drawdown_pct")),
            "mc_ruin_probability_pct": _number(item.get("mc_ruin_probability_pct")),
            "quality_passed": market.get("quality_passed") if isinstance(market.get("quality_passed"), bool) else None,
            "rejection_reasons": [str(reason)[:240] for reason in reasons[:5]] if isinstance(reasons, list) else [],
        })
    news_filtering = briefing.get("news_filtering") if isinstance(briefing.get("news_filtering"), dict) else {}
    news_count = news_filtering.get("included_news_count")
    return {
        "available": True, "status": status, "advisory_only": True,
        "generated_at": generated.isoformat(), "age_seconds": max(0.0, age),
        "freshness_threshold_seconds": max_age_seconds,
        "portfolio_risk_posture": str(briefing.get("portfolio_risk_posture") or "UNKNOWN")[:64],
        "news_items": news_count if isinstance(news_count, int) and not isinstance(news_count, bool) else None,
        "asset_count": len(assets),
        "approved_asset_count": sum(1 for asset in assets if asset["selected_candidate_id"] != "NONE"),
        "assets": assets, "warnings": warnings,
    }


RESEARCH_DIAGNOSTICS_DIR = Path(__file__).resolve().parents[1] / "reports" / "research"
FEATURE_DIAGNOSTICS_REPORT_PATH = RESEARCH_DIAGNOSTICS_DIR / "feature_signal_diagnostics_latest.json"
EXECUTION_FRICTION_REPORT_PATH = RESEARCH_DIAGNOSTICS_DIR / "execution_friction_sensitivity_latest.json"


def read_signal_advisory_status(
    *,
    diagnostics_path: str | Path = FEATURE_DIAGNOSTICS_REPORT_PATH,
    friction_path: str | Path = EXECUTION_FRICTION_REPORT_PATH,
    max_age_seconds: int = RESEARCH_REPORT_MAX_AGE_SECONDS,
) -> dict[str, Any]:
    """Read-only advisory summary of Phase B/C signal diagnostics and promotion gates."""
    from app.analysis.portfolio_readiness import (
        assess_signal_quality_advisory,
        evaluate_promotion_criteria,
    )

    if isinstance(max_age_seconds, bool) or not isinstance(max_age_seconds, int) or max_age_seconds <= 0:
        raise ValueError("max_age_seconds must be a positive integer")

    unavailable = {
        "available": False,
        "status": "NOT_AVAILABLE",
        "advisory_only": True,
        "live_trading_authorized": False,
        "execution_enabled": False,
        "generated_at": None,
        "age_seconds": None,
        "freshness_threshold_seconds": max_age_seconds,
        "signal_quality": None,
        "promotion_readiness": None,
        "validated_hypothesis_count": 0,
        "tested_hypothesis_count": 0,
        "warnings": ["No feature/signal diagnostic report is available."],
    }

    diag_file = Path(diagnostics_path)
    if not diag_file.is_file():
        return unavailable
    try:
        diag = json.loads(diag_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return dict(unavailable, status="INVALID", warnings=["Feature/signal diagnostic report is not valid JSON."])

    if (
        not isinstance(diag, dict)
        or diag.get("trading_enabled") is not False
        or diag.get("execution_enabled") is not False
    ):
        return dict(unavailable, status="INVALID", warnings=["Diagnostic report is malformed or missing advisory safety flags."])

    raw_ts = diag.get("generated_at")
    age = _age_seconds(raw_ts)
    if age is None:
        return dict(unavailable, status="INVALID", warnings=["Diagnostic report timestamp is invalid or timezone-naive."])

    warnings: list[str] = []
    status = "HEALTHY"
    if age > max_age_seconds:
        status = "STALE"
        warnings.append(f"Feature/signal diagnostic report is older than {max_age_seconds // 3600} hours.")

    baseline = diag.get("baseline") or {}
    holdout = baseline.get("holdout_non_overlapping") or {}
    holdout_bs = baseline.get("holdout_bootstrap") or {}
    assumptions = diag.get("assumptions") or {}
    hypotheses = diag.get("locked_hypotheses_holdout") or []
    cost_hurdle = _number(assumptions.get("approx_round_trip_cost_pct"))
    if cost_hurdle is None:
        cost_hurdle = 0.30

    positive_friction_scenarios = 0
    friction_file = Path(friction_path)
    if friction_file.is_file():
        try:
            fric = json.loads(friction_file.read_text(encoding="utf-8"))
            if isinstance(fric, dict):
                for row in fric.get("delay_bootstrap") or []:
                    non = (row or {}).get("non_overlapping") or {}
                    m = _number(non.get("mean_net_return_pct"))
                    ci_low = _number((row or {}).get("ci95_low_pct"))
                    if m is not None and m > 0 and ci_low is not None and ci_low > 0:
                        positive_friction_scenarios += 1
        except (OSError, UnicodeError, json.JSONDecodeError):
            warnings.append("Execution-friction report could not be parsed; treated as 0 positive scenarios.")
    else:
        warnings.append("Execution-friction report not found; treated as 0 positive scenarios.")

    validated = [h for h in hypotheses if isinstance(h, dict) and h.get("verdict") == "VALIDATED"]
    min_holm_p = min(
        (_number(h.get("holdout_p_positive_holm")) for h in hypotheses if isinstance(h, dict) and _number(h.get("holdout_p_positive_holm")) is not None),
        default=1.0,
    )
    holdout_folds = assumptions.get("holdout_folds") or []
    best_pos_folds = max(
        (int(h.get("holdout_positive_folds") or 0) for h in hypotheses if isinstance(h, dict)),
        default=0,
    )

    signal_quality = assess_signal_quality_advisory(
        expected_gross_return_pct=_number(holdout.get("mean_gross_return_pct")),
        round_trip_cost_pct=cost_hurdle,
    )
    promotion = evaluate_promotion_criteria(
        oos_events=int(holdout.get("events") or 0),
        mean_gross_return_pct=_number(holdout.get("mean_gross_return_pct")),
        mean_net_return_pct=_number(holdout.get("mean_net_return_pct")),
        round_trip_cost_pct=cost_hurdle,
        ci95_low_pct=_number(holdout_bs.get("ci95_low_pct")),
        holm_p_value=min_holm_p,
        positive_folds=best_pos_folds,
        total_folds=len(holdout_folds),
        execution_friction_positive_scenarios=positive_friction_scenarios,
        funding_covers_full_sample=False,
    )

    warnings.extend(signal_quality["warnings"])
    if not validated:
        warnings.append(
            f"0/{len(hypotheses)} locked diagnostic hypotheses passed untouched holdout validation; strategy remains unvalidated."
        )
    warnings.append(
        "Funding history is capped at ~179 days and does not cover the full one-year OHLCV sample."
    )

    return {
        "available": True,
        "status": status,
        "advisory_only": True,
        "live_trading_authorized": False,
        "execution_enabled": False,
        "generated_at": raw_ts,
        "age_seconds": age,
        "freshness_threshold_seconds": max_age_seconds,
        "holdout_baseline": {
            "events": int(holdout.get("events") or 0),
            "mean_gross_return_pct": _number(holdout.get("mean_gross_return_pct")),
            "mean_net_return_pct": _number(holdout.get("mean_net_return_pct")),
            "ci95_low_pct": _number(holdout_bs.get("ci95_low_pct")),
            "ci95_high_pct": _number(holdout_bs.get("ci95_high_pct")),
            "round_trip_cost_pct": cost_hurdle,
        },
        "signal_quality": signal_quality,
        "promotion_readiness": promotion,
        "validated_hypothesis_count": len(validated),
        "tested_hypothesis_count": len(hypotheses),
        "warnings": warnings,
    }


PHASE_H_REPORT_PATH = Path(__file__).resolve().parents[1] / "reports" / "research" / "phase_h_unified_latest.json"


def read_phase_h_report(
    report_path: str | Path = PHASE_H_REPORT_PATH,
    *,
    max_age_seconds: int = RESEARCH_REPORT_MAX_AGE_SECONDS,
) -> dict[str, Any]:
    """Read the Phase H report artifact without recomputing or mutating research."""
    from datetime import datetime, timezone

    unavailable = {
        "available": False,
        "status": "NOT_AVAILABLE",
        "report_status": None,
        "freshness_status": "NOT_AVAILABLE",
        "advisory_only": True,
        "execution_authority": "none",
        "deployment_ready": False,
        "component_statuses": {},
        "components": {},
        "claim_support_summary": {"claim_count": 0, "status_counts": {}},
        "warnings": ["No Phase H integration report is available. Supply an explicit input manifest and run the offline integration runner."],
    }
    if isinstance(max_age_seconds, bool) or not isinstance(max_age_seconds, int) or max_age_seconds <= 0:
        raise ValueError("max_age_seconds must be a positive integer")
    path = Path(report_path)
    if not path.is_file():
        return unavailable
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return dict(unavailable, status="INVALID", freshness_status="INVALID", warnings=["Phase H report is unreadable or invalid JSON."])
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != 1
        or payload.get("report_type") != "phase_h_unified_research_intelligence"
        or payload.get("advisory_only") is not True
        or payload.get("execution_authority") != "none"
        or payload.get("deployment_ready") is not False
        or not isinstance(payload.get("component_statuses"), dict)
        or not isinstance(payload.get("components"), dict)
    ):
        return dict(unavailable, status="INVALID", freshness_status="INVALID", warnings=["Phase H report failed schema or advisory-boundary validation."])
    try:
        generated = datetime.fromisoformat(str(payload.get("generated_at", "")).replace("Z", "+00:00"))
        if generated.tzinfo is None or generated.utcoffset() is None:
            raise ValueError("timezone-aware generated_at required")
    except (ValueError, OverflowError):
        return dict(unavailable, status="INVALID", freshness_status="INVALID", warnings=["Phase H report timestamp is missing or invalid."])
    age = (datetime.now(timezone.utc) - generated.astimezone(timezone.utc)).total_seconds()
    freshness = "HEALTHY"
    warnings = list(payload.get("warnings", [])) if isinstance(payload.get("warnings"), list) else []
    if age < -300:
        freshness = "STALE"
        warnings.append("Phase H report timestamp is more than five minutes in the future; check system clock.")
    elif age > max_age_seconds:
        freshness = "STALE"
        warnings.append(f"Phase H report is older than {max_age_seconds // 3600} hours.")
    elif age < 0:
        warnings.append("Phase H report timestamp is slightly in the future.")
    return {
        **payload,
        "available": True,
        "report_status": payload.get("status"),
        "freshness_status": freshness,
        "age_seconds": max(0.0, age),
        "freshness_threshold_seconds": max_age_seconds,
        "warnings": list(dict.fromkeys(warnings)),
    }
