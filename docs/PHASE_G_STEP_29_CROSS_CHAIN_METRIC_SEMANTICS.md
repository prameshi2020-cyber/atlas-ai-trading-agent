# Phase G / Step 29 — Cross-Chain Metric Semantics

Date: 2026-12-26

## Scope

This step adds a dedicated knowledge entry and claim-level evidence for cross-chain measurement semantics. It is documentation and research-governance work only. No chain data is fetched, no collector is added, and no market or production database is changed.

## Findings

1. **UTXO versus account state.** Bitcoin transactions consume previous outputs and create new UTXOs; wallet balances aggregate unspent outputs. Ethereum exposes account state and distinguishes externally-owned accounts from contract accounts. A raw address or balance count therefore has different structural meaning across these models.
2. **Solana account semantics.** Solana accounts are general state containers with lamports, data, owner, executable, and rent_epoch fields. Addresses may be public keys or program-derived addresses; program-owned data accounts are not necessarily end-user wallets.
3. **Active addresses are not users.** Coin Metrics explicitly cautions that addresses do not map one-to-one to individuals and that low-cost address creation or transactions can make activity counts easy to inflate.
4. **Provider definitions diverge.** Glassnode's basic active-address metric counts addresses participating in successful transactions and separately offers a contract-call-inclusive metric. Coin Metrics' weekly metric includes broader protocol ledger changes and documents failed-transaction / zero-value / self-transfer cases for ETH. Similar metric names are not sufficient for equivalence.
5. **Circulating supply is methodology-dependent.** CoinGecko describes token-team inputs and verification; for smart-contract tokens, it may deduct locked balances from total supply using addresses supplied by token teams. Market-cap inputs must preserve the provider's circulating-supply methodology rather than silently substitute a raw token total-supply field.

## ATLAS measurement contract

Before consuming or comparing an on-chain feature, preserve:
- chain and protocol model (UTXO, account, extended UTXO, or other);
- provider and exact metric identifier/version;
- entity/address/account/contract/program inclusion rules;
- successful versus failed transaction treatment;
- contract calls, instructions, staking, rewards, voting, and other ledger-change inclusion;
- aggregation interval, timezone, unit, and denominator;
- total, circulating, unlocked, bridged, or otherwise adjusted supply basis;
- methodology revision and point-in-time availability.

Do not normalize raw active-address counts across chains as if they were user counts. Do not compare circulating-supply series without reconciling locked-token treatment, token-team disclosures, and provider methodology. If the definition cannot be reconciled, mark the feature non-comparable and abstain rather than manufacture equivalence.

## Claim-support ledger

Added five reviewed claims under cross_chain_metric_semantics. Six primary/provider methodology sources were added. The registry now contains 31 entries and 61 sources; the claim ledger contains 37 claims, 33 reviewed across 10 entries.

## Safety boundary

Advisory-only. No execution authority, API ingestion, scheduler, atlas.db, market-feed database, StrategyEngine, RiskState, Broker, or Execution changes.

## Verification

Focused regression and Phase G static verification are recorded after execution. Full repository regression is not implied unless explicitly run.


Final verification: **37 passed across five focused knowledge files** (claim-support ledger, registry validation, retrieval, source audit, and evaluation). Retrieval benchmark expanded to **47/47 Top-1**, recall@3 1.0, MRR 1.0; all five negative controls abstained. Registry valid: 31 entries / 61 sources, zero unresolved or unreferenced sources. Source audit: 54 current / 7 unknown / 0 stale. Claim ledger: 37 total / 33 reviewed across 10 entries, 31 supports and 4 partial-support assessments. Static Phase G verification returned **PHASE_G_VERIFICATION_OK** and git diff --check passed. Full repository suite was not run.
