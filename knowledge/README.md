# ATLAS Trading Knowledge Base

Curated, version-controlled research. This is not a signal feed and grants no execution authority.

## Evidence policy
- Prefer primary sources, peer-reviewed research, regulators, exchange specifications, and professional education.
- Books are conceptual foundations; do not copy copyrighted chapters or treat any author's framework as universal.
- Social posts, influencer calls, screenshots, and testimonials are unverified leads, never direct signals.
- Empirical claims are conditional on asset, venue, timeframe, sample, fees, liquidity, and regime.
- Backtests must include fees, spread, slippage, funding, latency, delistings, and survivorship where relevant.
- Separate research approval from execution approval. This library cannot change risk limits, strategy parameters, or orders.

## Core playbook
### Capital preservation
Size from equity risk budget and stop distance, adjusted for contract value, fees, and slippage. A stop is a thesis invalidation point, not an arbitrary percentage; gaps and illiquidity can exceed planned loss. Monitor portfolio exposure, correlation, concentration, drawdown, and liquidity.

### Net edge, not attractive charts
Require positive expectancy after costs, adequate sample size, chronological out-of-sample stability, and tolerable drawdown. Report trade count, profit factor, Sharpe/Sortino, max drawdown, exposure, turnover, worst period, and benchmark together. Never select by total return alone.

### Overfitting control
Record every tested variant. Use chronological train/validation/test splits, walk-forward evaluation, purging/embargo where labels overlap, parameter sensitivity, multiple-testing-aware diagnostics, and a final untouched holdout. Prefer broad parameter plateaus over one sharp optimum.

### Execution friction
Model maker/taker fees, spread, slippage, market impact, partial fills, latency, funding, and borrow costs. Stress costs above the base assumption. OHLCV bars cannot fully reconstruct queue position or adverse selection.

### Regime awareness
Distinguish trend, range, volatility states, and transitions using causal features only. Momentum, breakout, and mean reversion vary by asset and regime. Never use future bars, forming candles, or look-ahead data.

### Crypto mechanics
Spot and perpetual futures are different products. Perpetuals have funding transfers, mark/index/last-price distinctions, liquidation mechanics, leverage, and venue-specific contract rules. Funding is a cost/income stream, not free alpha. Interpret funding, open interest, liquidation prints, and venue-specific long/short ratios jointly but cautiously; rising OI does not reveal the net direction of new risk. Thin books, token unlocks, exchange outages, stablecoin depegs, custody incidents, and liquidation cascades are material risks.

### Liquidity and portfolio risk
Displayed order-book liquidity is not guaranteed; orders can be canceled. Measure spread, depth, volume, participation, and market impact. Correlations can rise in stress; ticker count alone does not establish diversification. Use portfolio drawdown, volatility, and expected shortfall where supported.

### News and social intelligence
Timestamp event time separately from publication time. Verify claims against primary sources. Classify fact, rumor, opinion, paid promotion, and unverifiable claims separately. Social sentiment is noisy and vulnerable to bots, coordinated campaigns, survivorship, and manipulation; it cannot override data-quality or risk gates.

### Operational safety
Fail closed on stale, incomplete, non-chronological, malformed, or inconsistent data. Monitor feed freshness, API errors, clock drift, reconnects, rate limits, and database health. Never silently substitute another venue or symbol. Paper results are not live execution results.

### Macro, rates, and data vintages
Separate CPI, PCE, GDP, employment, policy rates, and market expectations by definition, reference period, release time, and revision status. A revised macro series is not necessarily the value known at the original decision time; preserve first-release values and use vintage-aware data where possible. Policy transmission is conditional and delayed, not a mechanical price rule.

### FX and cross-asset context
FX spot and most derivatives are OTC and fragmented; central-bank reference rates and BIS turnover statistics are context, not executable quotes. Carry is exposed to currency moves, leverage, volatility, and funding reversals. Cross-asset correlations are regime-dependent and cannot be treated as permanent hedges.

### Gold, equities, and fund flows
Gold demand has jewellery, technology, investment, and central-bank channels; distinguish physical ETF holdings changes from cash fund flows and price-driven AUM changes. For equities, prefer primary regulatory filings and preserve XBRL units, contexts, periods, and filing timestamps. ETF net issuance, mutual-fund cash flows, secondary-market turnover, and COT positioning are different datasets with different delays and revisions.

### News and event studies
Store event time, publication time, ingestion time, reference period, consensus capture time, actual value, prior revision, and primary-source provenance separately. A market move around an event is not proof of causation; anticipation, concurrent news, revisions, and liquidity can confound attribution.

## Books: original high-level notes
- **Trading and Exchanges — Larry Harris:** participants, order types, liquidity, spread, and market impact.
- **Market Microstructure Theory — Maureen O'Hara:** price formation, information asymmetry, liquidity, and market design.
- **Algorithmic Trading — Ernest P. Chan:** systematic hypotheses, backtesting discipline, and implementation pitfalls.
- **Advances in Financial Machine Learning — Marcos López de Prado:** leakage control, purged validation, meta-labeling, and backtest overfitting.
- **Trading Systems and Methods — Perry J. Kaufman:** strategy families, robustness, and portfolio/system evaluation.
- **The Art and Science of Technical Analysis — Adam Grimes:** market structure, trend/range behavior, and testable hypotheses.
- **Trading in the Zone — Mark Douglas:** process discipline under uncertainty; not a source of predictive edge.

## Interpretation rules
- Published anomaly ≠ executable strategy; statistical significance ≠ net economic significance.
- High win rate can coexist with negative expectancy; inspect payoff asymmetry.
- High profit factor from few trades is weak evidence.
- Sharpe can be unstable under fat tails, serial dependence, and small samples.
- Drawdown path and recovery time matter, not just terminal return.
- Missing data is not zero; unknown is not healthy.
- Never extrapolate BTC results to all altcoins or spot results to perpetuals.

The Python package `app.knowledge` exposes deterministic retrieval and a separate injected-LLM `ResearchAdvisor`. The advisor is advisory-only, treats supplied evidence as untrusted data, and is intentionally not wired into the candidate selector or execution path.

See `sources.json` for curated sources and evidence classes.


## Registry and retrieval quality gates

Run the local registry integrity check before changing entries or sources:

```powershell
& .\.venv\Scripts\python.exe scripts\validate_knowledge_registry.py
```

This checks entry/source identifiers, required fields, HTTPS source URLs, duplicate IDs, and complete cross-file source references. It emits a deterministic SHA-256 digest and never changes the registries.

Run the offline retrieval regression benchmark after changing retrieval weights or corpus topics:

```powershell
& .\.venv\Scripts\python.exe scripts\benchmark_knowledge_retrieval.py
```

The benchmark measures top-1 accuracy, Recall@3, and mean reciprocal rank over the curated query set. It uses no external services.

ResearchAdvisor returns structured source metadata alongside its answer. Bracketed citations are checked against the source IDs actually retrieved for the question; an unsupported source ID fails closed. This validates citation identity, not whether the cited publication substantively proves every sentence.

Run the read-only knowledge coverage inventory:

```powershell
& .\.venv\Scripts\python.exe scripts\audit_knowledge_coverage.py
```

The report compares the current corpus with 16 target research areas. A `covered` status means only that the configured entry-count threshold was met; it does not certify evidence quality, freshness, source independence, or completeness. See `docs/PHASE_G_STEP_3_KNOWLEDGE_COVERAGE_AUDIT.md` and `docs/PHASE_G_STEP_5_FX_EQUITY_RESEARCH_DEPTH.md` for audit history and current depth gaps.

Run the offline source freshness/provenance inventory:

```powershell
& .\.venv\Scripts\python.exe scripts\audit_knowledge_sources.py --as-of 2026-12-25
```

A current status records direct URL reachability and page identity only. It is not claim-level validation or proof of source independence. Unknown means no verification date is recorded, not that a URL is broken. See `docs/PHASE_G_STEP_6_SOURCE_FRESHNESS_AND_PROVENANCE_AUDIT.md`.


## Claim-to-source support review

Run the read-only, claim-level evidence review ledger using:
scripts/audit_claim_support.py --json

The ledger separates direct support, partial support, and explicitly unreviewed claims. A valid schema does not mean all claims are supported. See docs/PHASE_G_STEP_24_CLAIM_TO_SOURCE_SUPPORT_REVIEW.md.
