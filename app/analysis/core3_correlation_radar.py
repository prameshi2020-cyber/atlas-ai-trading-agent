from __future__ import annotations

import csv
import json
import math
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

SCHEMA_VERSION = "1.0.0"
DEFAULT_BASKET: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "PAXGUSDT")
DEFAULT_WINDOWS_DAYS: tuple[int, ...] = (20, 60)
CRYPTO_CONCENTRATION_THRESHOLD = 0.75


@dataclass(frozen=True)
class DailyBar:
    date: str
    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class TriggerHint:
    symbol: str
    state: str = "CASH"
    distance_to_trigger_pct: float | None = None


class RadarInputError(ValueError):
    """Raised when required CSV inputs are missing, malformed, or non-finite."""


def _parse_finite_float(raw: str | None, field: str, row_idx: int, symbol: str) -> float:
    if raw is None or raw.strip() == "":
        raise RadarInputError(f"{symbol} row {row_idx}: missing {field}")
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise RadarInputError(f"{symbol} row {row_idx}: invalid {field}={raw!r}") from exc
    if not math.isfinite(value) or value <= 0.0:
        raise RadarInputError(f"{symbol} row {row_idx}: non-positive/non-finite {field}={value!r}")
    return value


def _normalize_date(raw: str | None, row_idx: int, symbol: str) -> str:
    if raw is None or not raw.strip():
        raise RadarInputError(f"{symbol} row {row_idx}: missing date/timestamp")
    token = raw.strip()
    if "T" in token:
        token = token.split("T", 1)[0]
    elif " " in token:
        token = token.split(" ", 1)[0]
    try:
        parsed = datetime.strptime(token, "%Y-%m-%d")
    except ValueError as exc:
        raise RadarInputError(f"{symbol} row {row_idx}: invalid date={raw!r}") from exc
    return parsed.strftime("%Y-%m-%d")


def load_and_validate_csv(csv_path: Path, symbol: str) -> list[DailyBar]:
    if not csv_path.exists() or not csv_path.is_file():
        raise RadarInputError(f"missing CSV for {symbol}: {csv_path}")

    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise RadarInputError(f"empty CSV header for {symbol}: {csv_path}")

        field_map = {name.strip().lower(): name for name in reader.fieldnames if name}
        date_col = field_map.get("date") or field_map.get("timestamp")
        required = ("open", "high", "low", "close")
        if not date_col or any(col not in field_map for col in required):
            raise RadarInputError(f"missing required OHLC/date columns for {symbol}: {csv_path}")

        by_date: dict[str, DailyBar] = {}
        row_count = 0
        for row_idx, row in enumerate(reader, start=2):
            row_count += 1
            day = _normalize_date(row.get(date_col), row_idx, symbol)
            if day in by_date:
                raise RadarInputError(f"{symbol}: duplicate date {day} at row {row_idx}")

            open_px = _parse_finite_float(row.get(field_map["open"]), "open", row_idx, symbol)
            high_px = _parse_finite_float(row.get(field_map["high"]), "high", row_idx, symbol)
            low_px = _parse_finite_float(row.get(field_map["low"]), "low", row_idx, symbol)
            close_px = _parse_finite_float(row.get(field_map["close"]), "close", row_idx, symbol)

            if low_px > high_px:
                raise RadarInputError(f"{symbol} row {row_idx}: low ({low_px}) > high ({high_px})")

            by_date[day] = DailyBar(
                date=day,
                open=open_px,
                high=high_px,
                low=low_px,
                close=close_px,
            )

        if row_count == 0:
            raise RadarInputError(f"no data rows in CSV for {symbol}: {csv_path}")

    return [by_date[d] for d in sorted(by_date.keys())]


def _pearson_corr(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    n = len(xs)
    if n < 2 or n != len(ys):
        return None
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    var_x = sum((x - mean_x) ** 2 for x in xs)
    var_y = sum((y - mean_y) ** 2 for y in ys)
    denom = math.sqrt(var_x * var_y)
    if denom == 0.0 or not math.isfinite(denom):
        return None
    corr = cov / denom
    if not math.isfinite(corr):
        return None
    return max(-1.0, min(1.0, corr))


def _compute_atr_pct(bars: Sequence[DailyBar], period: int = 14) -> float | None:
    if len(bars) < 2:
        return None
    trs: list[float] = []
    for idx in range(1, len(bars)):
        prev_close = bars[idx - 1].close
        curr = bars[idx]
        tr = max(
            curr.high - curr.low,
            abs(curr.high - prev_close),
            abs(curr.low - prev_close),
        )
        trs.append(tr)
    window = trs[-period:] if len(trs) >= period else trs
    atr = sum(window) / len(window)
    last_close = bars[-1].close
    if last_close <= 0.0 or not math.isfinite(atr):
        return None
    return round((atr / last_close) * 100.0, 4)


def _pair_key(a: str, b: str) -> str:
    return f"{a}-{b}"


def build_core3_radar_report(
    *,
    data_dir: Path,
    basket: Sequence[str] = DEFAULT_BASKET,
    windows_days: Sequence[int] = DEFAULT_WINDOWS_DAYS,
    trigger_hints: dict[str, TriggerHint] | None = None,
    generated_at_utc: str | None = None,
) -> dict:
    symbols = [s.strip().upper() for s in basket if s.strip()]
    if len(symbols) != 3:
        raise RadarInputError("basket must contain exactly 3 symbols for core-3 radar")

    windows = sorted({int(w) for w in windows_days if int(w) > 0})
    if not windows:
        raise RadarInputError("windows_days must contain at least one positive integer")

    bars_by_symbol: dict[str, list[DailyBar]] = {}
    for sym in symbols:
        csv_path = data_dir / f"{sym}_1d.csv"
        if not csv_path.exists():
            alt_path = data_dir / f"{sym.lower()}_1d.csv"
            csv_path = alt_path if alt_path.exists() else csv_path
        bars_by_symbol[sym] = load_and_validate_csv(csv_path, sym)

    date_sets = {sym: {b.date for b in bars_by_symbol[sym]} for sym in symbols}
    common_dates = sorted(set.intersection(*date_sets.values()))
    if not common_dates:
        raise RadarInputError("no overlapping dates across basket CSVs")

    union_dates = set.union(*date_sets.values())
    missing_dates_by_symbol = {
        sym: len(union_dates - date_sets[sym]) for sym in symbols
    }

    aligned_closes: dict[str, list[float]] = {sym: [] for sym in symbols}
    bar_maps = {sym: {b.date: b for b in bars_by_symbol[sym]} for sym in symbols}
    for day in common_dates:
        for sym in symbols:
            aligned_closes[sym].append(bar_maps[sym][day].close)

    returns_by_symbol: dict[str, list[float]] = {}
    for sym in symbols:
        closes = aligned_closes[sym]
        returns_by_symbol[sym] = [
            (closes[i] / closes[i - 1]) - 1.0 for i in range(1, len(closes))
        ]

    pairs = [
        (symbols[0], symbols[1]),
        (symbols[0], symbols[2]),
        (symbols[1], symbols[2]),
    ]

    degraded_reasons: list[str] = []
    if any(count > 0 for count in missing_dates_by_symbol.values()):
        degraded_reasons.append("unaligned_calendar_dates")

    correlations_payload: dict[str, dict[str, float | None] | bool | str] = {}
    n_returns = len(next(iter(returns_by_symbol.values())))

    for win in windows:
        window_key = f"window_{win}d"
        window_map: dict[str, float | None] = {}
        if n_returns < win:
            degraded_reasons.append(f"insufficient_overlap_for_{win}d")
            for a, b in pairs:
                window_map[_pair_key(a, b)] = None
        else:
            for a, b in pairs:
                corr = _pearson_corr(returns_by_symbol[a][-win:], returns_by_symbol[b][-win:])
                window_map[_pair_key(a, b)] = round(corr, 4) if corr is not None else None
        correlations_payload[window_key] = window_map

    primary_win_key = f"window_{windows[0]}d"
    primary_map = correlations_payload[primary_win_key]
    crypto_pair_corr = primary_map.get(_pair_key(symbols[0], symbols[1])) if isinstance(primary_map, dict) else None
    crypto_concentration_flag = bool(
        isinstance(crypto_pair_corr, (int, float))
        and crypto_pair_corr >= CRYPTO_CONCENTRATION_THRESHOLD
    )

    gold_sym = symbols[2]
    gold_corrs = [
        val
        for key, val in (primary_map.items() if isinstance(primary_map, dict) else [])
        if gold_sym in key.split("-") and isinstance(val, (int, float))
    ]
    if not gold_corrs:
        gold_hedge_regime = "UNKNOWN"
    elif max(gold_corrs) <= 0.25:
        gold_hedge_regime = "DIVERSIFYING"
    elif max(gold_corrs) <= 0.60:
        gold_hedge_regime = "NEUTRAL"
    else:
        gold_hedge_regime = "CORRELATED"

    correlations_payload["crypto_concentration_flag"] = crypto_concentration_flag
    correlations_payload["gold_hedge_regime"] = gold_hedge_regime

    hints = trigger_hints or {}
    radar_rows: list[dict] = []
    for sym in symbols:
        hint = hints.get(sym, TriggerHint(symbol=sym))
        atr_pct = _compute_atr_pct(bars_by_symbol[sym])
        dist = hint.distance_to_trigger_pct
        if dist is not None and not math.isfinite(dist):
            raise RadarInputError(f"non-finite distance_to_trigger_pct for {sym}")
        atr_norm = (
            round(abs(dist) / atr_pct, 4)
            if (dist is not None and atr_pct is not None and atr_pct > 0.0)
            else None
        )
        radar_rows.append(
            {
                "symbol": sym,
                "state": hint.state,
                "distance_to_trigger_pct": round(dist, 4) if dist is not None else None,
                "atr_pct": atr_pct,
                "atr_normalized_distance": atr_norm,
                "rank_closest": 0,
            }
        )

    radar_rows.sort(
        key=lambda item: (
            item["distance_to_trigger_pct"] is None,
            abs(item["distance_to_trigger_pct"]) if item["distance_to_trigger_pct"] is not None else float("inf"),
            item["symbol"],
        )
    )
    for idx, row in enumerate(radar_rows, start=1):
        row["rank_closest"] = idx

    status = "DEGRADED" if degraded_reasons else "OK"
    timestamp = generated_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    return {
        "schema_version": SCHEMA_VERSION,
        "mode": "advisory_only",
        "generated_at_utc": timestamp,
        "as_of_date": common_dates[-1],
        "status": status,
        "degraded_reasons": degraded_reasons,
        "basket": symbols,
        "windows_days": windows,
        "alignment": {
            "overlap_rows": len(common_dates),
            "missing_dates_by_symbol": missing_dates_by_symbol,
        },
        "correlations": correlations_payload,
        "trigger_radar": radar_rows,
    }


def render_markdown_report(report: dict) -> str:
    lines = [
        "# Core-3 Correlation & Trigger Radar (Advisory-Only)",
        "",
        f"- **Status:** `{report['status']}`",
        f"- **As of Date:** `{report['as_of_date']}`",
        f"- **Overlap Rows:** `{report['alignment']['overlap_rows']}`",
        f"- **Crypto Concentration Flag:** `{report['correlations']['crypto_concentration_flag']}`",
        f"- **Gold Hedge Regime:** `{report['correlations']['gold_hedge_regime']}`",
    ]
    if report["degraded_reasons"]:
        lines.append(f"- **Degraded Reasons:** `{', '.join(report['degraded_reasons'])}`")

    lines.extend(["", "## Correlations", ""])
    for win in report["windows_days"]:
        key = f"window_{win}d"
        pairs = report["correlations"].get(key, {})
        if isinstance(pairs, dict):
            summary = ", ".join(f"{k}={v}" for k, v in pairs.items())
            lines.append(f"- **{win}d:** {summary}")

    lines.extend(
        [
            "",
            "## Trigger Radar",
            "",
            "| Rank | Symbol | State | Distance (%) | ATR (%) | ATR-Norm Dist |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
    )
    for row in report["trigger_radar"]:
        dist = "N/A" if row["distance_to_trigger_pct"] is None else f"{row['distance_to_trigger_pct']:.4f}"
        atr = "N/A" if row["atr_pct"] is None else f"{row['atr_pct']:.4f}"
        norm = "N/A" if row["atr_normalized_distance"] is None else f"{row['atr_normalized_distance']:.4f}"
        lines.append(
            f"| {row['rank_closest']} | {row['symbol']} | {row['state']} | {dist} | {atr} | {norm} |"
        )

    lines.append("")
    return "\n".join(lines)


def _atomic_write_text(target_path: Path, content: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target_path.name}.", dir=str(target_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def write_radar_artifacts(report: dict, output_dir: Path) -> tuple[Path, Path]:
    json_path = output_dir / "latest.json"
    md_path = output_dir / "latest.md"
    _atomic_write_text(json_path, json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    _atomic_write_text(md_path, render_markdown_report(report))
    return json_path, md_path


def load_trigger_hints_from_advisory_json(advisory_json_path: Path | None) -> dict[str, TriggerHint]:
    if advisory_json_path is None or not advisory_json_path.exists():
        return {}
    payload = json.loads(advisory_json_path.read_text(encoding="utf-8"))
    items = payload.get("assets") or payload.get("symbols") or payload.get("rows") or []
    hints: dict[str, TriggerHint] = {}
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            sym = str(item.get("symbol", "")).strip().upper()
            if not sym:
                continue
            raw_state = item.get("latest_state")
            if raw_state is None:
                raw_state = item.get("state", "CASH")
            state = str(raw_state).strip().upper() or "CASH"
            dist_raw = item.get("latest_distance_to_trigger_pct")
            if dist_raw is None:
                dist_raw = item.get("distance_to_trigger_pct")
            dist: float | None = None
            if isinstance(dist_raw, (int, float)) and not isinstance(dist_raw, bool) and math.isfinite(dist_raw):
                dist = float(dist_raw)
            hints[sym] = TriggerHint(symbol=sym, state=state, distance_to_trigger_pct=dist)
    return hints