from __future__ import annotations

import json
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / "knowledge" / "sources.json"
VERIFIED_IDS = {
    "fed_monetary_policy", "fed_sep_guide", "bls_cpi_methods", "bea_gdp_methods",
    "fred_alfred_api", "bis_fx_triennial", "bis_fx_execution", "ecb_fx_reference_rates",
    "wgc_gold_market_primer", "wgc_gold_etf_flows", "sec_edgar_apis",
    "ici_etf_net_issuance", "cftc_cot_reports", "imf_bpm6", "bis_fx_turnover_2025",
    "bis_fx_swaps_basis", "bis_carry_trade_policy", "cfa_income_statement_analysis",
    "cfa_equity_valuation", "cfa_financial_reporting_quality", "damodaran_cost_of_capital",
    "cftc_crypto_risk", "cftc_pump_dump", "cftc_digital_asset_frauds",
    "cme_cvol_index", "cme_cvol_skew", "binance_usdm_api", "bybit_v5_market",
    "gateio_futures_api", "binance_funding", "binance_funding_faq",
    "binance_spot_streams", "coinglass_derivatives_overview",
    "glassnode_exchange_metrics", "okx_public_market", "cme_position_size",
    "cfa_portfolio", "cfa_risk_measurement", "cfa_trade_execution",
    "aqr_century_trend", "carver_systematic_trading", "wu_pinsky_2026",
}

payload = json.loads(PATH.read_text(encoding="utf-8"))
updated = 0
for source in payload["sources"]:
    if source.get("id") not in VERIFIED_IDS:
        continue
    metadata = {
        "last_verified_at": "2026-12-25",
        "verification_status": "reachable",
        "verification_method": "direct_page_open",
        "verification_scope": "URL reachability and page identity only; not claim-level support or source-independence certification",
    }
    if any(source.get(key) != value for key, value in metadata.items()):
        source.update(metadata)
        updated += 1
PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(json.dumps({"sources_marked": updated, "verified_ids": len(VERIFIED_IDS), "idempotent": True}, indent=2))
