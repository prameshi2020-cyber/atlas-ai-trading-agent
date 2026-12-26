from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRIES = ROOT / "knowledge" / "entries.json"
SOURCES = ROOT / "knowledge" / "sources.json"

new_sources = [
    {"id":"imf_bpm6","title":"Balance of Payments and International Investment Position Manual, Sixth Edition","publisher":"International Monetary Fund","type":"international_official_methodology","url":"https://data.imf.org/-/media/iData/External-Storage/Documents/73FBCD5B6CDE4D289C60B9B0CAA40622/en/2-bpm6.pdf"},
    {"id":"bis_fx_turnover_2025","title":"OTC Foreign Exchange Turnover in April 2025","publisher":"Bank for International Settlements","type":"central_bank_statistics","url":"https://www.bis.org/publications/202509-commentary-otc-derivatives"},
    {"id":"bis_fx_swaps_basis","title":"The Basic Mechanics of FX Swaps and Cross-Currency Basis Swaps","publisher":"Bank for International Settlements","type":"central_bank_research","url":"https://www.bis.org/publications/basic-mechanics-fx-swaps-and-cross-currency-basis-swaps"},
    {"id":"bis_carry_trade_policy","title":"Monetary Policy Transmission to Exchange Rates: The Role of Currency Carry Trades","publisher":"Bank for International Settlements","type":"central_bank_research","url":"https://www.bis.org/publications/bulletin-124-monetary-policy-transmission-exchange-rates-role-currency-carry-trades"},
    {"id":"cfa_income_statement_analysis","title":"Analyzing Income Statements","publisher":"CFA Institute","type":"professional_education","url":"https://www.cfainstitute.org/insights/professional-learning/refresher-readings/2026/analyzing-income-statements"},
    {"id":"cfa_equity_valuation","title":"Equity Valuation: Applications and Processes","publisher":"CFA Institute","type":"professional_education","url":"https://www.cfainstitute.org/insights/professional-learning/refresher-readings/2026/equity-valuation-applications-and-processes"},
    {"id":"cfa_financial_reporting_quality","title":"Evaluating Quality of Financial Reports","publisher":"CFA Institute","type":"professional_education","url":"https://www.cfainstitute.org/insights/professional-learning/refresher-readings/2026/evaluating-quality-financial-reports"},
    {"id":"damodaran_cost_of_capital","title":"The Cost of Capital","publisher":"Aswath Damodaran, NYU Stern School of Business","type":"academic_valuation_method","url":"https://pages.stern.nyu.edu/~adamodar/pdfiles/papers/costofcapital.pdf"}
]

new_entries = [
{
"id":"fx_balance_of_payments_and_market_turnover",
"title":"FX balance of payments, external accounts, and market turnover",
"domain":"fx",
"evidence_level":"international_official_methodology_and_central_bank_statistics",
"summary":"Balance-of-payments statistics organize cross-border transactions across goods and services, primary and secondary income, capital, and financial accounts. They describe external flows over a reference period and are not a real-time measure of speculative positioning. BIS Triennial Survey turnover statistics describe activity in OTC FX markets using defined reporting dealers, sales-desk locations, instruments, and reporting bases; they are subject to methodology and revision constraints.",
"application":"For FX regime research, preserve country, currency, account category, transaction versus position measure, valuation basis, period, publication date, and vintage. Compare current-account, financial-account, reserve, and market-turnover data as distinct observations. Do not equate aggregate turnover with net capital flow or directional investor positioning.",
"limitations":"Balance-of-payments data are periodic, can be revised, and may be affected by valuation and classification differences. BIS turnover is gross trading activity, not net demand, and the reporting basis includes defined dealer populations and can include related-entity transactions depending on the statistic. Neither series alone forecasts exchange rates.",
"tags":["FX","foreign exchange","balance of payments","BOP","international investment position","capital flows","currency regime","BIS turnover","external accounts","reserves"],
"sources":["imf_bpm6","bis_fx_turnover_2025","bis_fx_triennial"]
},
{
"id":"fx_swaps_forwards_basis_and_carry",
"title":"FX swaps, forwards, cross-currency basis, and carry risk",
"domain":"fx",
"evidence_level":"central_bank_research_and_market_mechanics",
"summary":"An FX swap combines an exchange of currencies at spot with a reverse exchange at a forward rate; it is commonly used for short-term foreign-currency funding and hedging. A cross-currency basis swap has a different structure and exchanges floating-rate cash flows as well as principal conventions. Covered interest parity deviations and cross-currency basis reflect funding, hedging demand, balance-sheet capacity, and market frictions; they are not automatically risk-free retail arbitrage. Carry trades remain exposed to exchange-rate moves, leverage, volatility, funding stress, and abrupt position unwinds.",
"application":"Keep spot, outright forwards, FX swaps, cross-currency swaps, and options as separate instrument types. Record both currency notionals, direction, maturity, settlement convention, forward points, basis quote convention, collateral, counterparty, and timestamp. Stress funding and exchange-rate reversal scenarios rather than evaluating carry from the rate differential alone.",
"limitations":"Dealer conventions, collateral terms, currency pairs, maturities, and market access materially affect pricing. BIS research identifies aggregate patterns but cannot reveal all individual positions or trader intent. Historical basis relationships are not guaranteed to persist.",
"tags":["FX swaps","forwards","cross currency basis","covered interest parity","carry trade","funding currency","currency hedging","OTC derivatives","basis risk"],
"sources":["bis_fx_swaps_basis","bis_fx_turnover_2025","bis_carry_trade_policy"]
},
{
"id":"equity_valuation_cash_flows_and_cost_of_capital",
"title":"Equity valuation, cash-flow definitions, and cost of capital",
"domain":"equities",
"evidence_level":"professional_education_and_academic_method",
"summary":"Equity valuation estimates the value of an ownership claim using expected future cash flows, comparable-asset multiples, or other methods appropriate to the business and purpose. Discounted cash-flow models must match the cash-flow definition to the discount rate: cash flows to the firm are discounted using the cost of capital, while cash flows to equity are discounted using the cost of equity. Required returns depend on currency-consistent risk-free rates, business and financial risk, and risk premia; terminal value and long-horizon assumptions can dominate the estimate.",
"application":"Build valuation scenarios from explicit revenue, margin, reinvestment, tax, working-capital, capital-structure, and discount-rate assumptions. Distinguish FCFF from FCFE, use consistent nominal/real and currency assumptions, show sensitivity to growth and discount rates, and compare intrinsic valuation with carefully selected peer multiples. Record as-of date and source vintage for every input.",
"limitations":"Valuation is highly sensitive to assumptions and is not an objective point truth or a price forecast. Beta, equity risk premium, terminal growth, and peer multiples are estimated and unstable. Relative multiples can compare mispriced or structurally different firms; DCF precision can be misleading when inputs are weak.",
"tags":["equities","equity valuation","DCF","discounted cash flow","FCFF","FCFE","cost of equity","cost of capital","WACC","equity risk premium","multiples","terminal value"],
"sources":["cfa_equity_valuation","damodaran_cost_of_capital","sec_edgar_apis"]
},
{
"id":"equity_earnings_and_reporting_quality",
"title":"Equity earnings quality, accounting choices, and financial-report integrity",
"domain":"equities",
"evidence_level":"professional_education_and_regulator_primary",
"summary":"Income-statement analysis should assess revenue and expense recognition, recurring versus non-recurring items, operating margins, dilution, and the relationship between earnings and cash generation. Financial-report quality concerns whether disclosures faithfully represent economic activity; earnings quality concerns persistence and economic substance. Accrual-heavy earnings, unusual working-capital movements, capitalized expenses, aggressive revenue recognition, repeated adjustments, restatements, and differences between net income and operating cash flow warrant investigation rather than automatic conclusions.",
"application":"Compare multiple periods and peer businesses; reconcile net income to operating cash flow; inspect receivables, inventory, contract assets, deferred revenue, capitalized costs, debt, share-based compensation, and non-GAAP reconciliations. Link every observation to the exact filing, period, unit, XBRL context, and filing acceptance time. Separate accounting red flags from proven misconduct.",
"limitations":"Accounting policies legitimately differ by business model and jurisdiction. Accruals or non-recurring items are prompts for investigation, not proof of manipulation. Reported data can be restated, and XBRL tags may not be comparable across issuers without contextual review.",
"tags":["equities","earnings quality","financial reporting quality","accounting","income statement","revenue recognition","accruals","cash flow quality","restatement","XBRL","non recurring items"],
"sources":["cfa_income_statement_analysis","cfa_financial_reporting_quality","sec_edgar_apis"]
}
]

def merge(path: Path, key: str, additions: list[dict]) -> int:
    payload = json.loads(path.read_text(encoding="utf-8"))
    rows = payload[key]
    existing = {row["id"] for row in rows}
    added = 0
    for row in additions:
        if row["id"] not in existing:
            rows.append(row)
            existing.add(row["id"])
            added += 1
    if key == "entries":
        payload["updated_at"] = "2026-12-25"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return added

source_count = merge(SOURCES, "sources", new_sources)
entry_count = merge(ENTRIES, "entries", new_entries)
print(json.dumps({
    "sources_added": source_count,
    "entries_added": entry_count,
    "source_total": len(json.loads(SOURCES.read_text(encoding="utf-8"))["sources"]),
    "entry_total": len(json.loads(ENTRIES.read_text(encoding="utf-8"))["entries"]),
    "idempotent": True
}, indent=2))
