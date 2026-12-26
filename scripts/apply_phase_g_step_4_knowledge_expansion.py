from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRIES = ROOT / "knowledge" / "entries.json"
SOURCES = ROOT / "knowledge" / "sources.json"

new_sources = [
    {"id":"fed_monetary_policy","title":"Monetary Policy","publisher":"Board of Governors of the Federal Reserve System","type":"central_bank_primary","url":"https://www.federalreserve.gov/monetarypolicy.htm"},
    {"id":"fed_sep_guide","title":"Guide to the Summary of Economic Projections","publisher":"Board of Governors of the Federal Reserve System","type":"central_bank_primary","url":"https://www.federalreserve.gov/monetarypolicy/guide-to-the-summary-of-economic-projections.htm"},
    {"id":"bls_cpi_methods","title":"Consumer Price Index: Concepts","publisher":"U.S. Bureau of Labor Statistics","type":"official_statistics_methodology","url":"https://www.bls.gov/opub/hom/cpi/concepts.htm"},
    {"id":"bea_gdp_methods","title":"GDP Release — Additional Information","publisher":"U.S. Bureau of Economic Analysis","type":"official_statistics_methodology","url":"https://www.bea.gov/news/gdp-release-additional-information"},
    {"id":"fred_alfred_api","title":"FRED API Overview and ALFRED Real-Time Data","publisher":"Federal Reserve Bank of St. Louis","type":"official_data_documentation","url":"https://fred.stlouisfed.org/docs/api/fred/overview.html"},
    {"id":"bis_fx_triennial","title":"Triennial Survey — Overview and Methodology","publisher":"Bank for International Settlements","type":"central_bank_statistics","url":"https://data.bis.org/topics/DER"},
    {"id":"bis_fx_execution","title":"The FX Trade Execution Landscape Through the Prism of the 2025 BIS Triennial Survey","publisher":"Bank for International Settlements","type":"central_bank_research","url":"https://www.bis.org/publications/qr-202512/fx-trade-execution-landscape-through-prism-2025-bis-triennial-survey"},
    {"id":"ecb_fx_reference_rates","title":"Euro Foreign Exchange Reference Rates","publisher":"European Central Bank","type":"central_bank_statistics","url":"https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates/html/index.en.html"},
    {"id":"wgc_gold_market_primer","title":"Gold Market Primer: Market Size and Structure","publisher":"World Gold Council","type":"industry_research_methodology","url":"https://www.gold.org/goldhub/research/market-primer/gold-market-primer-market-size-and-structure"},
    {"id":"wgc_gold_etf_flows","title":"Gold ETF Holdings and Flows — Data and Methodology","publisher":"World Gold Council","type":"industry_data_methodology","url":"https://www.gold.org/goldhub/data/global-gold-backed-etf-holdings-and-flows"},
    {"id":"sec_edgar_apis","title":"EDGAR Application Programming Interfaces","publisher":"U.S. Securities and Exchange Commission","type":"regulator_primary_documentation","url":"https://www.sec.gov/search-filings/edgar-application-programming-interfaces"},
    {"id":"ici_etf_net_issuance","title":"Estimated ETF Net Issuance","publisher":"Investment Company Institute","type":"industry_statistics_methodology","url":"https://www.ici.org/research/stats/etf_flows"},
    {"id":"cftc_cot_reports","title":"About the Commitments of Traders Reports","publisher":"U.S. Commodity Futures Trading Commission","type":"regulator_primary_methodology","url":"https://www.cftc.gov/MarketReports/CommitmentsofTraders/AbouttheCOTReports/index.htm"}
]

new_entries = [
{
"id":"macro_policy_and_indicator_transmission",
"title":"Macroeconomic indicators and monetary-policy transmission",
"domain":"macro",
"evidence_level":"official_statistics_and_central_bank_primary",
"summary":"Policy rates, inflation, labor-market conditions, output, and financial conditions jointly inform central-bank decisions and market repricing. The Federal Reserve describes monetary policy as pursuing maximum employment and price stability and implements policy primarily through the federal funds rate, while using additional tools and communications. CPI, PCE inflation, GDP, and employment are distinct measures with different coverage, construction, release schedules, and revision properties; no single release mechanically determines asset prices.",
"application":"For macro research, store the indicator definition, geography, unit, seasonal adjustment, reference period, release timestamp, revision status, and contemporaneous market expectations. Compare actual releases with expectations and prior revisions; distinguish policy decisions, forward guidance, and market-implied expectations.",
"limitations":"Policy transmission is state-dependent and delayed. Market prices may anticipate releases, react to surprises rather than levels, or move for concurrent reasons. The Federal Reserve's Summary of Economic Projections records individual participants' conditional assessments, not a binding collective forecast or guaranteed policy path.",
"tags":["macro","macroeconomics","central bank","federal reserve","monetary policy","interest rates","inflation","CPI","PCE","GDP","employment","economic indicators","policy transmission"],
"sources":["fed_monetary_policy","fed_sep_guide","bls_cpi_methods","bea_gdp_methods"]
},
{
"id":"macro_data_vintages_and_revisions",
"title":"Macroeconomic data vintages, revisions, and point-in-time integrity",
"domain":"macro_data",
"evidence_level":"official_data_methodology",
"summary":"Economic time series can be revised after initial publication as additional surveys, administrative records, seasonal factors, or benchmark updates become available. A current historical series may therefore differ from the value known to market participants on the original release date. FRED provides access to FRED and ALFRED data services, including real-time-period concepts that support vintage-aware analysis.",
"application":"For event studies and historical backtests, preserve the first-release value, release timestamp, vintage/realtime period, later revisions, and series metadata. Prefer ALFRED or archived release snapshots when reconstructing what was knowable at a historical decision time; never silently replace first-release values with revised history.",
"limitations":"Vintage availability and revision policy vary by series and provider. A data vintage does not by itself establish the exact timestamp at which every participant received or traded on the information. Seasonal-adjustment and benchmark revisions can complicate comparisons.",
"tags":["macro data","data vintage","ALFRED","FRED","revisions","point in time","look ahead bias","release timestamp","economic calendar"],
"sources":["fred_alfred_api","bls_cpi_methods","bea_gdp_methods"]
},
{
"id":"fx_market_structure_and_reference_rates",
"title":"Foreign-exchange market structure, carry, and reference-rate limitations",
"domain":"fx",
"evidence_level":"central_bank_statistics_and_research",
"summary":"Spot FX and most FX derivatives trade over the counter through a fragmented network of dealers and venues rather than one consolidated central limit order book. BIS turnover statistics are compiled from reporting dealers across participating jurisdictions and use defined reporting populations and collection bases. Currency carry is exposed to exchange-rate moves, volatility, leverage, funding conditions, and position unwinds; an interest-rate differential is not a guaranteed return. ECB euro reference rates are informational benchmarks, not executable transaction quotes.",
"application":"Keep spot, forwards, swaps, and options distinct; record pair orientation, quote/base currency, venue or source, timestamp, bid/ask where available, and settlement conventions. Use BIS statistics for market-structure context, central-bank reference rates for informational comparisons, and executable venue quotes for any transaction-cost analysis.",
"limitations":"OTC fragmentation means no single public feed captures the whole market. BIS turnover data are periodic aggregates, not real-time liquidity or directional positioning. Reference rates are not tradable prices. Carry performance is highly regime-dependent and can reverse sharply when funding currencies or volatility change.",
"tags":["FX","foreign exchange","forex","currency","exchange rate","carry trade","OTC","BIS","reference rates","currency risk","FX swaps"],
"sources":["bis_fx_triennial","bis_fx_execution","ecb_fx_reference_rates"]
},
{
"id":"gold_market_drivers_and_flows",
"title":"Gold market drivers, demand composition, and fund-flow interpretation",
"domain":"precious_metals",
"evidence_level":"industry_research_and_data_methodology",
"summary":"Gold demand spans jewellery, technology, investment, and central-bank activity. Relevant drivers can include economic growth, risk and uncertainty, opportunity cost through interest rates and currency movements, and investment momentum. World Gold Council gold-ETF reporting distinguishes changes in physical gold holdings (demand) from money moving into or out of funds (fund flows); these are related but not identical measurements.",
"application":"Research gold using multiple independent dimensions: real and nominal yields, broad currency strength, inflation expectations, geopolitical/financial risk, central-bank demand, physically backed ETF holdings and flows, futures positioning, and physical demand. Preserve each measure's definition, unit, geography, period, and source; compare flows with price and holdings rather than treating one metric as a standalone signal.",
"limitations":"World Gold Council analysis and data are useful industry research but are not a complete census of every gold transaction. Gold can rise or fall despite a commonly cited driver because expectations, positioning, liquidity, and competing demand channels interact. ETF flow definitions vary; changes in assets under management can reflect price changes rather than net subscriptions.",
"tags":["gold","precious metals","commodities","real yields","US dollar","central bank gold","gold ETF","ETF holdings","fund flows","safe haven","gold demand"],
"sources":["wgc_gold_market_primer","wgc_gold_etf_flows","cftc_cot_reports"]
},
{
"id":"equities_fundamental_filings_and_events",
"title":"Equity fundamentals, regulatory filings, and point-in-time disclosure",
"domain":"equities",
"evidence_level":"regulator_primary_documentation",
"summary":"Public-company analysis should prioritize issuer filings and the underlying financial statements, risk factors, and management discussion rather than relying only on headlines or third-party summaries. SEC EDGAR provides public access to filings and APIs for submission histories and extracted XBRL facts. XBRL facts require interpretation of taxonomy concepts, units, contexts, reporting periods, dimensions, and filing dates; similarly named values are not automatically comparable across issuers.",
"application":"For each financial fact, retain issuer CIK, accession number, form type, filing acceptance timestamp, period start/end or instant, unit, taxonomy/tag, dimensions, and source filing. Separate reported values from analyst calculations, use filing-date point-in-time snapshots for backtests, and track restatements or amended filings explicitly.",
"limitations":"XBRL tagging practices and extensions differ across companies; frames may align calendar periods that do not match fiscal periods. Filings can be amended, restated, or contain non-GAAP measures. A reported fundamental metric is not a valuation conclusion or a price forecast.",
"tags":["equities","stocks","fundamentals","earnings","valuation","financial statements","SEC","EDGAR","XBRL","10-K","10-Q","8-K","corporate events","filing timestamp"],
"sources":["sec_edgar_apis"]
},
{
"id":"etf_flows_creation_redemption_and_positioning",
"title":"ETF net issuance, fund flows, and positioning-data interpretation",
"domain":"fund_flows",
"evidence_level":"industry_statistics_and_regulator_methodology",
"summary":"ETF net issuance is generally measured as gross share issuance minus gross redemptions, while mutual-fund net flows use different cash-flow concepts. Weekly ETF flow figures may be estimates and can be revised; monthly reported values can differ. Gold ETF holdings changes and dollar fund flows are distinct. CFTC Commitments of Traders reports summarize positions for defined reportable categories and markets on a periodic schedule; they do not reveal every participant's intent or the full market's positioning.",
"application":"Store flow series with provider, publication date, reference period, estimate/final status, asset category, classification rules, and revisions. Do not compare ETF net issuance directly with mutual-fund net cash flows without reconciling definitions. Interpret fund flows, holdings, price returns, and COT positioning jointly and as separate observations.",
"limitations":"Fund-flow estimates may be revised, categories depend on provider classification, and aggregate flows can conceal offsetting fund-level activity. ETF secondary-market trading volume is not equivalent to primary-market creation/redemption. COT reports are delayed, threshold-based, and incomplete views of market exposure.",
"tags":["ETF flows","fund flows","net issuance","creation redemption","institutional flows","COT","commitments of traders","futures positioning","gold ETF","flow estimates"],
"sources":["ici_etf_net_issuance","wgc_gold_etf_flows","cftc_cot_reports"]
},
{
"id":"cross_asset_macro_transmission_and_correlation",
"title":"Cross-asset macro transmission and conditional correlation",
"domain":"cross_asset",
"evidence_level":"central_bank_and_industry_research_method",
"summary":"Interest-rate expectations, real yields, currency moves, risk appetite, liquidity, and policy surprises can transmit across FX, sovereign bonds, equities, gold, commodities, and crypto. The sign and magnitude of relationships are conditional on the shock, horizon, market regime, and positioning. Correlation is descriptive, can change abruptly, and does not establish a stable hedge or causal channel.",
"application":"Build cross-asset analysis from timestamp-aligned series with consistent return horizons, currency denomination, market calendars, and release vintages. Separate levels from surprises, nominal from real yields, spot from total-return series, and contemporaneous correlation from lead-lag hypotheses. Stress correlations in risk-off and liquidity events and test out of sample.",
"limitations":"Different assets trade on different calendars and hours; stale prices and asynchronous releases can create spurious lead-lag patterns. Historical correlations are not stable risk guarantees. Macroeconomic narratives should not be treated as causal explanations without identification and robustness checks.",
"tags":["cross asset","intermarket","macro transmission","correlation regime","real yields","US dollar","risk appetite","liquidity","gold equities FX crypto"],
"sources":["fed_monetary_policy","bis_fx_execution","wgc_gold_market_primer","fred_alfred_api"]
},
{
"id":"news_event_study_provenance_and_surprise",
"title":"News and economic-event research: provenance, surprise, and attribution",
"domain":"event_research",
"evidence_level":"official_release_methodology_and_research_method",
"summary":"An event study must distinguish the underlying event time, official publication time, data reference period, and the time a market feed ingested the release. For scheduled economic releases, the surprise relative to a timestamped expectation can be more informative than the headline level, while revisions to prior periods may also matter. For corporate events, the issuer's regulatory filing and acceptance timestamp are stronger provenance than an unsourced summary.",
"application":"Record primary-source URL or filing accession, event identifier, event time, publication timestamp and timezone, ingestion time, reference period, consensus source and capture time, actual value, prior value, revision, and affected instruments. Use narrow pre-specified event windows, control for overlapping announcements, and compare with a suitable benchmark.",
"limitations":"Consensus datasets may be proprietary, revised, or sampled differently. Price moves around an event do not prove causation; anticipation, leakage, concurrent news, liquidity, and market-wide shocks can confound attribution. Event windows and event definitions chosen after observing outcomes create selection bias.",
"tags":["news","event study","event time","publication time","release timestamp","economic calendar","surprise","consensus","corporate events","filings","provenance","revisions"],
"sources":["fed_sep_guide","bls_cpi_methods","bea_gdp_methods","sec_edgar_apis"]
}
]

def merge_by_id(path: Path, key: str, additions: list[dict]) -> int:
    payload = json.loads(path.read_text(encoding="utf-8"))
    rows = payload[key]
    existing = {row["id"] for row in rows}
    added = 0
    for row in additions:
        if row["id"] in existing:
            continue
        rows.append(row)
        existing.add(row["id"])
        added += 1
    if key == "entries":
        payload["updated_at"] = "2026-12-25"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return added

source_count = merge_by_id(SOURCES, "sources", new_sources)
entry_count = merge_by_id(ENTRIES, "entries", new_entries)
print(json.dumps({
    "sources_added": source_count,
    "entries_added": entry_count,
    "source_total": len(json.loads(SOURCES.read_text(encoding="utf-8"))["sources"]),
    "entry_total": len(json.loads(ENTRIES.read_text(encoding="utf-8"))["entries"]),
    "idempotent": True
}, indent=2))
