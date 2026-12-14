# ATLAS Offline Research & Advisory CLI Suite

All CLIs documented here are **strictly offline, advisory, and read-only**:

- They load only local `.csv` / `.json` OHLCV files and local RSS `.xml` / news `.json` files.
- They **never** connect to an exchange, never place orders, and never modify risk or strategy parameters.
- They **refuse** any input or output path with a database suffix (`.db`, `.sqlite`, `.sqlite3`) or named `atlas.db`, protecting `data/atlas.db`.
- They never import `app.trading`, `app.risk`, `app.strategy`, or any network library (`requests`, `httpx`, `aiohttp`, `ccxt`, `socket`, `urllib.request`).
- All JSON output is strict: serialized with `json.dumps(..., allow_nan=False)`.

Run everything from the repository root with the project interpreter:

```powershell
.\.venv\Scripts\python.exe -m <module> [flags]
```

---

## CLI reference

### 1. `app.analysis.history_loader` — history loading & comparison report

Offline CSV/JSON OHLCV loader and multi-asset regime/volatility comparison.

| Flag | Required | Description |
| --- | --- | --- |
| `--asset SYMBOL:ASSET_CLASS:TIMEFRAME:PATH1[,PATH2...]` | yes (repeatable) | Instrument spec; `ASSET_CLASS` ∈ `CRYPTO`, `FX`, `GOLD`, `STOCKS`; multiple comma-separated paths are stitched in order. |
| `--resample-to TF` | no | Optional causal resample target (e.g. `5m`, `15m`, `1h`). |
| `--sort-timestamps` | no | Sort rows ascending before stitching (otherwise out-of-order timestamps fail closed). |
| `--format markdown\|json` | no (default `markdown`) | Output rendering. |
| `--output PATH` | no | Write report to file; database extensions refused. |

### 2. `app.analysis.offline_quant_runner` — per-symbol quant tournament

Full quant lab for one symbol: 6-strategy tournament, friction sweep, Monte Carlo audit, HTML dashboard, optional isolated experiment store.

| Flag | Required | Description |
| --- | --- | --- |
| `--symbol SYMBOL` | yes | Instrument symbol. |
| `--asset-class CLASS` | yes | One of `CRYPTO`, `FX`, `GOLD`, `STOCKS`. |
| `--timeframe TF` | no (default `1m`) | Native timeframe of input files. |
| `--files PATH1[,PATH2...]` | yes | Ordered local `.csv`/`.json` OHLCV chunks. |
| `--resample-to TF` | no | Resample target. |
| `--sort-timestamps` | no | Sort before stitching. |
| `--mc-simulations N` | no (default `250`) | Monte Carlo bootstrap count. |
| `--mc-seed N` | no (default `42`) | Deterministic RNG seed. |
| `--store-db PATH` | no | **Isolated** research SQLite path (e.g. `data/research_experiments.db`); refuses `atlas.db`. |
| `--html-out PATH` | no | HTML dashboard output. |
| `--json-out PATH` | no | JSON summary output. |

### 3. `app.analysis.multi_asset_tournament` — cross-asset tournament

Runs the quant tournament per asset and aggregates into a single advisory report (selected candidate, approved count, best OOS return/Sharpe/drawdown, MC ruin probability, rejection reasons).

| Flag | Required | Description |
| --- | --- | --- |
| `--asset SYMBOL:ASSET_CLASS:TIMEFRAME:PATH1[,PATH2...]` | yes (repeatable) | One per instrument; duplicate symbols fail closed. |
| `--resample-to TF` | no | Resample target. |
| `--sort-timestamps` | no | Sort before stitching. |
| `--mc-simulations N` | no (default `100`) | Monte Carlo count per asset. |
| `--mc-seed N` | no (default `42`) | Deterministic RNG seed. |
| `--format markdown\|json` | no (default `markdown`) | Output rendering. |
| `--output PATH` | no | Output file; refuses `.db`/`.sqlite`/`.sqlite3`/`atlas.db`. |

### 4. `app.analysis.portfolio_correlation` — correlation & drawdown overlap

Pairwise Pearson/Spearman/high-vol stress correlations and drawdown overlap on exactly aligned UTC bars.

| Flag | Required | Description |
| --- | --- | --- |
| `--asset SYMBOL:ASSET_CLASS:TIMEFRAME:PATH1[,PATH2...]` | yes (repeatable, **minimum 2**) | Fails closed with fewer than 2 assets. |
| `--resample-to TF` | no | Resample target. |
| `--sort-timestamps` | no | Sort before stitching. |
| `--min-aligned-bars N` | no (default `30`) | Minimum overlapping return bars per pair. |
| `--drawdown-threshold-pct X` | no (default `2.0`) | Drawdown threshold for overlap stats. |
| `--high-vol-quantile Q` | no (default `0.75`) | Quantile for stress correlation; must be in `[0.5, 1.0)`. |
| `--format markdown\|json` | no (default `markdown`) | Output rendering. |
| `--output PATH` | no | Output file; refuses database paths. |

### 5. `app.analysis.research_briefing` — unified advisory briefing

Combines regime/volatility comparison, portfolio correlation, and macro-news sentiment into one briefing with advisory stances per asset class and an overall portfolio risk posture.

| Flag | Required | Description |
| --- | --- | --- |
| `--asset SYMBOL:ASSET_CLASS:TIMEFRAME:PATH1[,PATH2...]` | yes (repeatable) | Market history inputs. |
| `--resample-to TF` | no | Resample target. |
| `--sort-timestamps` | no | Sort before stitching. |
| `--headline TEXT` | no (repeatable) | Inline advisory headline (timestamped at run time). |
| `--news-source LABEL` | no (default `manual`) | Source label for `--headline` items. |
| `--news-file PATH` | no (repeatable) | Local news file: `.xml` (RSS) or `.json` (list or `{"items": [...]}`); refuses DB extensions and missing files. |
| `--max-news-age-hours H` | no | Positive float; older headlines are excluded **and counted** (lookahead-safe). |
| `--format markdown\|json` | no (default `markdown`) | Output rendering. |
| `--output PATH` | no | Output file; refuses database paths. |

Causality guarantees: headlines published **after** the briefing time are excluded and reported in `news_filtering.excluded_future_news_count`; stale ones in `excluded_stale_news_count`.

### 6. `app.news.analyzer` — headline scorer

Deterministic in-memory sentiment/risk scoring for headlines (zero network).

| Flag | Required | Description |
| --- | --- | --- |
| `--headline TEXT` | yes (repeatable) | Headline text to score. |
| `--source LABEL` | no (default `manual`) | Source label. |
| `--json` | no | Emit strict JSON instead of a text summary. |

### 7. `app.analysis.journal_analytics` — trade journal analytics

Offline analytics over local closed-trade exports: win/loss/breakeven counts, win rate, gross profit/loss, net PnL, fees, profit factor, expectancy, max consecutive losses, and peak-to-trough equity drawdown, plus per-symbol and per-exit-reason breakdowns.

| Flag | Required | Description |
| --- | --- | --- |
| `--trades-file PATH` | yes | Local `.csv` or `.json` closed-trade export; `.db` / `.sqlite` / `.sqlite3` / `atlas.db` refused. |
| `--initial-capital X` | no (default `10000.0`) | Starting equity for drawdown computation; must be finite and positive. |
| `--format markdown\|json` | no (default `markdown`) | Output rendering. JSON is strict (`allow_nan=False`); profit factor is `null` when there are no losses. |
| `--output PATH` | no | Write report to file; database extensions refused. |

Fail-closed behaviour: empty trade sets, missing/invalid required fields, non-finite values, non-positive quantities or prices, zero/negative initial capital, and missing files all raise instead of producing partial reports.

### 8. `app.analysis.parameter_sensitivity` — parameter neighborhood stability

Evaluates walk-forward out-of-sample stability across deterministic parameter perturbations (0.75× / 1.0× / 1.25× of the family's base parameters) for one strategy family on one instrument, and classifies the neighborhood:

- **ROBUST** — ≥75% of perturbed points keep an OOS pass rate ≥50%.
- **MODERATE** — ≥50% of points keep an OOS pass rate ≥50%.
- **FRAGILE** — below 50%; the base parameter edge does not survive its neighborhood.

Also reports Sharpe dispersion and return dispersion (population std-dev across neighbors) when at least two finite samples exist.

| Flag | Required | Description |
| --- | --- | --- |
| `--symbol SYMBOL` | yes | Instrument symbol. |
| `--asset-class CLASS` | yes | One of `CRYPTO`, `FX`, `GOLD`, `STOCKS`. |
| `--timeframe TF` | no (default `1m`) | Native timeframe of input files. |
| `--files PATH1[,PATH2...]` | yes | Ordered local `.csv`/`.json` OHLCV chunks; database extensions refused. |
| `--resample-to TF` | no | Optional causal resample target (e.g. `5m`, `15m`, `1h`). |
| `--sort-timestamps` | no | Sort rows ascending before stitching. |
| `--strategy-family FAMILY` | no (default `trend_breakout`) | One of `trend_breakout`, `mean_reversion`, `momentum_pullback`. |
| `--format markdown\|json` | no (default `markdown`) | Output rendering; JSON strict (`allow_nan=False`). |
| `--output PATH` | no | Write report to file; database extensions refused. |

Fail-closed: unknown strategy family, failed data-quality gate, insufficient post-warmup bars (fewer than `train_bars + test_bars`, including after resampling), and database-suffixed paths all raise.

PowerShell 7 examples:

```powershell
.\.venv\Scripts\python.exe -m app.analysis.parameter_sensitivity `
  --symbol BTCUSDT --asset-class CRYPTO --timeframe 1h `
  --files "data/research/btcusdt_1h.csv" `
  --strategy-family trend_breakout `
  --format markdown
```

```powershell
.\.venv\Scripts\python.exe -m app.analysis.parameter_sensitivity `
  --symbol XAUUSD --asset-class GOLD --timeframe 1m `
  --files "data/research/xauusd_1m.csv" `
  --resample-to 1h --sort-timestamps `
  --strategy-family mean_reversion `
  --format json `
  --output "reports/xauusd_sensitivity.json"
```

### 9. `app.analysis.research_pipeline` — unified end-to-end orchestrator

Runs the full advisory stack in one offline pass: unified briefing (regime/volatility + correlation + news), multi-asset tournament, and per-symbol parameter sensitivity. Writes a fixed set of artifacts into `--output-dir`.

| Flag | Required | Description |
| --- | --- | --- |
| `--asset SYMBOL:ASSET_CLASS:TIMEFRAME:PATH1[,PATH2...]` | yes (repeatable) | Market history inputs; duplicate symbols fail closed. |
| `--resample-to TF` | no | Optional causal resample target (e.g. `5m`, `15m`, `1h`). |
| `--sort-timestamps` | no | Sort rows ascending before stitching. |
| `--news-file PATH` | no (repeatable) | Local news file: `.xml` (RSS) or `.json` (list or `{"items": [...]}`); DB extensions refused. |
| `--max-news-age-hours H` | no | Positive float; older headlines are excluded **and counted** (lookahead-safe). |
| `--strategy-family FAMILY` | no (default `trend_breakout`) | One of `trend_breakout`, `mean_reversion`, `momentum_pullback`; drives the sensitivity stage. |
| `--mc-simulations N` | no (default `100`) | Monte Carlo bootstrap count per asset in the tournament stage. |
| `--mc-seed N` | no (default `42`) | Deterministic RNG seed. |
| `--output-dir DIR` | yes | Directory for generated artifacts; refuses database paths (`atlas.db` included). |

Generated artifacts inside `--output-dir`:

| File | Content |
| --- | --- |
| `briefing.md` | Unified briefing: portfolio posture, per-asset-class advisory stances, correlation section, macro-news highlights. |
| `tournament.md` | Multi-asset tournament: selected candidates, approved counts, best OOS metrics, MC ruin probabilities, rejection reasons. |
| `sensitivity_<SYMBOL>.md` | One file per quality-passing symbol: perturbed-parameter points, pass ratio, dispersions, stability classification. |
| `pipeline_summary.json` | Combined strict-JSON snapshot of all three stages (`allow_nan=False`), under keys `briefing`, `tournament`, `sensitivity`. |

Database-path refusal: any `--asset` path, `--news-file`, or `--output-dir` ending in `.db` / `.sqlite` / `.sqlite3` — or named `atlas.db` — raises `ValueError` before any computation or file write.

PowerShell 7 example across CRYPTO, GOLD, FX, and STOCKS with an offline news file:

```powershell
.\.venv\Scripts\python.exe -m app.analysis.research_pipeline `
  --asset "BTCUSDT:CRYPTO:1h:data/research/btcusdt_1h.csv" `
  --asset "XAUUSD:GOLD:1h:data/research/xauusd_1h.csv" `
  --asset "EURUSD:FX:1h:data/research/eurusd_1h.csv" `
  --asset "AAPL:STOCKS:1h:data/research/aapl_1h.csv" `
  --news-file "data/research/macro_wire.xml" `
  --max-news-age-hours 24 `
  --strategy-family trend_breakout `
  --mc-simulations 50 --mc-seed 42 `
  --output-dir "reports/pipeline_run"
```

---

## Closed-trade CSV / JSON schema (for `journal_analytics`)

Required fields in every trade record:

| Field | Type | Notes |
| --- | --- | --- |
| `symbol` | string | Non-empty instrument symbol (upper-cased on load). |
| `side` | string | Non-empty, e.g. `LONG` / `SHORT`. |
| `quantity` | number | Finite, strictly positive. |
| `entry_price` | number | Finite, strictly positive. |
| `exit_price` | number | Finite, strictly positive. |
| `pnl` | number | Finite realized PnL of the closed trade. |

Optional fields:

| Field | Type | Notes |
| --- | --- | --- |
| `fee` | number | Default `0.0` when absent. |
| `entry_time` | string | Free-form timestamp label. |
| `exit_time` | string | Free-form timestamp label. |
| `exit_reason` | string | Default `"unspecified"`; used for the per-reason breakdown. |
| `status` | string | Default `"closed"`. |

CSV example:

```csv
symbol,side,quantity,entry_price,exit_price,pnl,fee,entry_time,exit_time,exit_reason,status
BTCUSDT,LONG,0.1,50000.0,52000.0,190.0,10.0,2026-12-01T10:00:00Z,2026-12-01T14:00:00Z,take_profit,closed
XAUUSD,LONG,1.0,2400.0,2450.0,40.0,10.0,2026-12-01T09:00:00Z,2026-12-01T15:00:00Z,take_profit,closed
EURUSD,SHORT,10000,1.10,1.10,0.0,5.0,2026-12-01T08:00:00Z,2026-12-01T12:00:00Z,manual_flat,closed
```

JSON example (list of objects, or a dict with a `trades` list):

```json
{
  "trades": [
    {
      "symbol": "BTCUSDT",
      "side": "LONG",
      "quantity": 0.1,
      "entry_price": 50000.0,
      "exit_price": 52000.0,
      "pnl": 190.0,
      "fee": 10.0,
      "entry_time": "2026-12-01T10:00:00Z",
      "exit_time": "2026-12-01T14:00:00Z",
      "exit_reason": "take_profit",
      "status": "closed"
    }
  ]
}
```

---

## Data schemas

### OHLCV CSV / JSON (required columns)

Column aliases (e.g. `time`, `date`, `o`, `h`, `l`, `c`, `vol`, `tick_volume`) are normalized automatically, but every canonical column must be present exactly once:

```
timestamp,open,high,low,close,volume
2026-10-01T00:00:00+00:00,50000.0,50100.0,49900.0,50050.0,800.0
```

- `timestamp`: ISO-8601 (UTC recommended) or numeric Unix epoch (s/ms/us/ns auto-detected). Parsed to UTC.
- `open/high/low/close`: finite, strictly positive.
- `volume`: finite, non-negative.
- Timestamps must be non-decreasing; duplicates across stitched chunks are deduplicated (conflicting values at identical timestamps fail closed). Pass `--sort-timestamps` to sort unsorted files.

JSON files may be a list of candle objects or a dict with a `candles`, `data`, `rows`, or `ohlcv` list.

### News RSS XML (`.xml`, for `--news-file` / `parse_rss_xml`)

```xml
<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <item>
    <title>Bitcoin ETF inflows surge on institutional adoption</title>
    <link>https://example.com/a</link>
    <description>Net inflows observed.</description>
    <pubDate>Mon, 01 Dec 2026 10:00:00 +0000</pubDate>
  </item>
</channel></rss>
```

`pubDate` (RFC-822) is parsed to UTC; items without it fall back to the run time.

### News JSON (`.json`, for `--news-file`)

A list of objects, or `{"items": [...]}`:

```json
{
  "items": [
    {
      "title": "Gold ETF sees steady inflows",
      "source": "wire",
      "published_at": "2026-12-01T08:00:00+00:00",
      "summary": "optional",
      "url": "https://example.com/g"
    }
  ]
}
```

- `title` required, non-empty; `source` optional (defaults to file stem); `published_at` optional ISO-8601 (naive values are assumed UTC; defaults to run time); `summary` and `url` optional.

---

## Database isolation rules

1. **Never** pass any path ending in `.db`, `.sqlite`, or `.sqlite3`, or named `atlas.db`, as an output (`--output`, `--html-out`, `--json-out`) — every CLI raises `ValueError` instead of writing.
2. `--news-file` and OHLCV inputs likewise refuse database extensions — a database is never read as market data.
3. The only permitted persistence is an **isolated research store** via `offline_quant_runner --store-db` (e.g. `data/research_experiments.db`); `atlas.db` is refused there too.
4. Tests and examples use `tmp_path` fixtures — `data/atlas.db` is never touched by the CLI suite.

---

## PowerShell 7 examples

All examples are copy-pasteable from the repo root and use four local fixture-style files:

```
data/research/btcusdt_1h.csv   (CRYPTO)
data/research/xauusd_1h.csv    (GOLD)
data/research/eurusd_1h.csv    (FX)
data/research/aapl_1h.csv      (STOCKS)
data/research/macro_wire.xml   (RSS news)
data/research/desk_notes.json  (JSON news)
```

### Multi-asset comparison (CRYPTO + GOLD + FX)

```powershell
.\.venv\Scripts\python.exe -m app.analysis.history_loader `
  --asset "BTCUSDT:CRYPTO:1h:data/research/btcusdt_1h.csv" `
  --asset "XAUUSD:GOLD:1h:data/research/xauusd_1h.csv" `
  --asset "EURUSD:FX:1h:data/research/eurusd_1h.csv" `
  --resample-to 1h --sort-timestamps --format markdown
```

### Offline quant tournament for one symbol (CRYPTO)

```powershell
.\.venv\Scripts\python.exe -m app.analysis.offline_quant_runner `
  --symbol BTCUSDT --asset-class CRYPTO --timeframe 1h `
  --files "data/research/btcusdt_1h.csv" `
  --mc-simulations 100 --mc-seed 42 `
  --html-out "reports/btcusdt_dashboard.html" `
  --json-out "reports/btcusdt_summary.json"
```

### Multi-asset tournament (CRYPTO + GOLD + FX + STOCKS)

```powershell
.\.venv\Scripts\python.exe -m app.analysis.multi_asset_tournament `
  --asset "BTCUSDT:CRYPTO:1h:data/research/btcusdt_1h.csv" `
  --asset "XAUUSD:GOLD:1h:data/research/xauusd_1h.csv" `
  --asset "EURUSD:FX:1h:data/research/eurusd_1h.csv" `
  --asset "AAPL:STOCKS:1h:data/research/aapl_1h.csv" `
  --mc-simulations 50 --mc-seed 42 --format json `
  --output "reports/tournament.json"
```

### Portfolio correlation (CRYPTO + GOLD, STOCKS + FX)

```powershell
.\.venv\Scripts\python.exe -m app.analysis.portfolio_correlation `
  --asset "BTCUSDT:CRYPTO:1h:data/research/btcusdt_1h.csv" `
  --asset "XAUUSD:GOLD:1h:data/research/xauusd_1h.csv" `
  --asset "AAPL:STOCKS:1h:data/research/aapl_1h.csv" `
  --asset "EURUSD:FX:1h:data/research/eurusd_1h.csv" `
  --min-aligned-bars 50 --drawdown-threshold-pct 2.0 --high-vol-quantile 0.75 `
  --format markdown --output "reports/correlation.md"
```

### Unified research briefing (all four classes + news + age filter)

```powershell
.\.venv\Scripts\python.exe -m app.analysis.research_briefing `
  --asset "BTCUSDT:CRYPTO:1h:data/research/btcusdt_1h.csv" `
  --asset "XAUUSD:GOLD:1h:data/research/xauusd_1h.csv" `
  --asset "EURUSD:FX:1h:data/research/eurusd_1h.csv" `
  --asset "AAPL:STOCKS:1h:data/research/aapl_1h.csv" `
  --news-file "data/research/macro_wire.xml" `
  --news-file "data/research/desk_notes.json" `
  --headline "Gold ETF inflows surge on dovish Fed commentary" `
  --news-source "research_desk" `
  --max-news-age-hours 24 `
  --format markdown --output "reports/briefing.md"
```

### Headline scorer (offline sentiment check)

```powershell
.\.venv\Scripts\python.exe -m app.news.analyzer `
  --headline "Bitcoin ETF approval drives record inflows" `
  --headline "Exchange hack triggers panic selloff" `
  --source manual --json
```

### Trade journal analytics (CSV export)

```powershell
.\.venv\Scripts\python.exe -m app.analysis.journal_analytics `
  --trades-file "data/research/closed_trades.csv" `
  --initial-capital 10000.0 `
  --format markdown
```

### Trade journal analytics (JSON export, custom capital, saved output)

```powershell
.\.venv\Scripts\python.exe -m app.analysis.journal_analytics `
  --trades-file "data/research/closed_trades.json" `
  --initial-capital 25000.0 `
  --format json `
  --output "reports/journal_summary.json"
```

---

## Advisory boundary

Every module above is advisory-only research tooling. Nothing in this suite submits orders, touches broker/risk state, or reads `data/atlas.db`. The AST boundary tests (`tests/test_ai_boundary_imports.py` plus per-module tests) continuously enforce the import restrictions documented here.
