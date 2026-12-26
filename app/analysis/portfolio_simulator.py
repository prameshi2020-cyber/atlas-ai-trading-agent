"""Research-only concurrent multi-asset portfolio simulator."""
from __future__ import annotations
import argparse, json, math
from bisect import bisect_left
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import numpy as np
import pandas as pd
from app.analysis.atr_sensitivity import _build_features
from app.analysis.feed_regime_backtest import DEFAULT_DB, DEFAULT_OUTPUT, DEFAULT_SYMBOLS, DEFAULT_TIMEFRAMES, load_closed_feed_candles
from app.analysis.strategy import StrategyEngine
from app.analysis.regime_backtest import classify_candle_regime

@dataclass(frozen=True, slots=True)
class PortfolioConfig:
    initial_capital: float = 10000.0
    risk_per_trade: float = 0.01
    max_positions: int = 3
    max_position_pct: float = 0.33
    max_total_exposure_pct: float = 1.00
    daily_loss_limit_pct: float = 0.05
    max_drawdown_pct: float = 0.10
    fee_pct_per_side: float = 0.10
    slippage_pct_per_side: float = 0.05
    stop_loss_atr: float = 1.5
    take_profit_atr: float = 3.0
    regime_aware: bool = True
    correlation_aware_sizing: bool = False
    correlation_lookback: int = 60

    def validate(self):
        for key in ("initial_capital","risk_per_trade","max_position_pct","max_total_exposure_pct","daily_loss_limit_pct","max_drawdown_pct","stop_loss_atr","take_profit_atr"):
            value = getattr(self,key)
            if isinstance(value,bool) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{key} must be finite and positive")
        if self.risk_per_trade > 1 or isinstance(self.max_positions,bool) or not isinstance(self.max_positions,int) or self.max_positions < 1:
            raise ValueError("invalid risk_per_trade or max_positions")
        if isinstance(self.correlation_lookback, bool) or not isinstance(self.correlation_lookback, int) or self.correlation_lookback < 10:
            raise ValueError("correlation_lookback must be an integer >= 10")
        if self.max_position_pct > 1 or self.max_total_exposure_pct > 1 or self.daily_loss_limit_pct > 1 or self.max_drawdown_pct > 1:
            raise ValueError("position, total exposure, daily loss and drawdown limits cannot exceed 100 percent")
        if self.max_position_pct > self.max_total_exposure_pct:
            raise ValueError("per-position exposure cannot exceed total exposure")
        if self.fee_pct_per_side < 0 or self.slippage_pct_per_side < 0 or self.fee_pct_per_side >= 100 or self.slippage_pct_per_side >= 100:
            raise ValueError("fees and slippage must be in [0,100)")

@dataclass(slots=True)
class Position:
    symbol: str
    side: str
    quantity: float
    entry_time: pd.Timestamp
    entry_price: float
    entry_reference: float
    stop_price: float
    target_price: float
    entry_fee: float
    entry_notional: float
    decision_regime: str
    funding_paid: float = 0.0

@dataclass(slots=True)
class ClosedTrade:
    symbol: str
    side: str
    entry_time: str
    exit_time: str
    entry_price: float
    exit_price: float
    quantity: float
    entry_notional: float
    gross_pnl: float
    fees: float
    funding_paid: float
    net_pnl: float
    return_on_entry_pct: float
    exit_reason: str
    decision_regime: str

def _equity(cash, positions, marks):
    value = cash
    for symbol,pos in positions.items():
        mark = marks.get(symbol,pos.entry_reference)
        pnl = (mark-pos.entry_price)*pos.quantity
        value += pnl if pos.side == "LONG" else -pnl
    return value

def _metrics(curve,trades,initial,bars_per_year):
    values=np.asarray([x["equity"] for x in curve],dtype=float)
    rets=np.diff(values)/np.maximum(values[:-1],1e-12) if len(values)>1 else np.array([])
    peaks=np.maximum.accumulate(values) if len(values) else np.array([initial])
    dd=(peaks-values)/np.maximum(peaks,1e-12) if len(values) else np.array([0.0])
    pnls=[t.net_pnl for t in trades]; wins=[x for x in pnls if x>0]; losses=[x for x in pnls if x<0]
    gw,gl=sum(wins),abs(sum(losses)); final=float(values[-1]) if len(values) else initial
    ret=(final/initial-1)*100; maxdd=float(np.max(dd)*100) if len(dd) else 0.0
    sharpe=sortino=None
    if len(rets)>=2 and float(np.std(rets,ddof=1))>0:
        sharpe=float(np.mean(rets)/np.std(rets,ddof=1)*math.sqrt(bars_per_year))
        downside=rets[rets<0]
        if len(downside) and float(np.std(downside))>0:
            sortino=float(np.mean(rets)/np.std(downside)*math.sqrt(bars_per_year))
    return {"initial_equity":round(initial,8),"final_equity":round(final,8),"total_return_pct":round(ret,6),
        "max_drawdown_pct":round(maxdd,6),"sharpe":round(sharpe,6) if sharpe is not None else None,
        "sortino":round(sortino,6) if sortino is not None else None,
        "calmar":round(ret/maxdd,6) if maxdd>0 else None,"total_trades":len(trades),
        "wins":len(wins),"losses":len(losses),"win_rate_pct":round(len(wins)/len(trades)*100,4) if trades else 0.0,
        "profit_factor":round(gw/gl,6) if gl>0 else (None if not wins else "UNBOUNDED"),
        "expectancy_usd":round(float(np.mean(pnls)),8) if pnls else 0.0,
        "fees_paid":round(sum(t.fees for t in trades),8),
        "funding_net_paid_usd":round(sum(t.funding_paid for t in trades),8),
        "turnover_usd":round(sum(t.entry_notional+abs(t.exit_price*t.quantity) for t in trades),8),
        "average_exposure_pct":round(float(np.mean([x["exposure_pct"] for x in curve])),4) if curve else 0.0,
        "bars":len(curve)}

class PortfolioSimulator:
    """Synchronized OHLCV portfolio engine with causal next-open fills."""
    def __init__(self,config=None):
        self.config=config or PortfolioConfig(); self.config.validate(); self.strategy=StrategyEngine()

    def run(self,frames:dict[str,pd.DataFrame],*,timeframe="1h",trade_start=None,trade_end=None,funding_rates=None):
        if not frames or len(frames)<2: raise ValueError("at least two symbol frames are required")
        clean={}
        for raw_symbol,raw in frames.items():
            symbol=raw_symbol.strip().upper()
            if not symbol or raw.empty: raise ValueError("symbols and frames must be non-empty")
            required={"timestamp","open","high","low","close","atr_14"}
            if required-set(raw.columns): raise ValueError(f"{symbol} missing columns: {sorted(required-set(raw.columns))}")
            f=raw.copy(); f["timestamp"]=pd.to_datetime(f.timestamp,utc=True,errors="coerce")
            if f.timestamp.isna().any() or f.timestamp.duplicated().any(): raise ValueError(f"{symbol} timestamps invalid or duplicated")
            f=f.sort_values("timestamp").reset_index(drop=True)
            nums=f[["open","high","low","close","atr_14"]].to_numpy(dtype=float)
            if not np.isfinite(nums[:,:4]).all() or (nums[:,:4]<=0).any() or np.isinf(nums[:,4]).any() or ((~np.isnan(nums[:,4])) & (nums[:,4]<=0)).any(): raise ValueError(f"{symbol} has invalid OHLCV/ATR")
            if (f.high<f[["open","close","low"]].max(axis=1)).any() or (f.low>f[["open","close","high"]].min(axis=1)).any():
                raise ValueError(f"{symbol} has invalid OHLC")
            clean[symbol]=f
        if len(clean)!=len(frames): raise ValueError("duplicate symbols after normalization")
        common=set.intersection(*(set(f.timestamp) for f in clean.values()))
        timeline=sorted(common)
        if len(timeline)<65: raise ValueError("fewer than 65 synchronized candles across symbols")
        start=pd.Timestamp(trade_start) if trade_start is not None else timeline[0]
        end=pd.Timestamp(trade_end) if trade_end is not None else timeline[-1]
        start=start.tz_localize("UTC") if start.tzinfo is None else start.tz_convert("UTC")
        end=end.tz_localize("UTC") if end.tzinfo is None else end.tz_convert("UTC")
        timeline=[t for t in timeline if t<=end]
        if len(timeline)<3 or start>timeline[-1]: raise ValueError("requested simulation window too short or invalid")
        indexed={s:f.set_index("timestamp",drop=False) for s,f in clean.items()}
        # Synchronized close-to-close returns; each sizing decision slices only through the prior closed bar.
        aligned_closes=pd.concat({s:f["close"] for s,f in indexed.items()},axis=1,join="inner").sort_index()
        synchronized_returns=aligned_closes.pct_change().replace([np.inf,-np.inf],np.nan).dropna()
        funding_by_bar={}
        funding_event_count=0
        for raw_symbol, events in (funding_rates or {}).items():
            symbol=raw_symbol.strip().upper()
            if symbol not in indexed: continue
            normalized=[]
            for raw_stamp, raw_rate in events:
                event_stamp=pd.Timestamp(raw_stamp)
                event_stamp=event_stamp.tz_localize("UTC") if event_stamp.tzinfo is None else event_stamp.tz_convert("UTC")
                rate=float(raw_rate)
                if not math.isfinite(rate) or abs(rate)>0.10: raise ValueError(f"invalid funding rate for {symbol}")
                normalized.append((event_stamp,rate))
            normalized.sort(key=lambda item:item[0])
            for event_stamp,rate in normalized:
                bar_index=bisect_left(timeline,event_stamp)
                if bar_index<len(timeline):
                    funding_by_bar.setdefault((bar_index,symbol),[]).append((event_stamp,rate))
                    funding_event_count+=1
        signal_cache={}
        for i in range(1,len(timeline)):
            decision=timeline[i-1]
            for symbol,frame in indexed.items():
                if decision not in frame.index: continue
                loc=frame.index.get_loc(decision); history=frame.iloc[:loc+1]
                signal=self.strategy.generate_signal(symbol,history)
                regime=classify_candle_regime(history).key if self.config.regime_aware else "UNGATED"
                action=signal.action
                if self.config.regime_aware and action=="BUY" and not regime.startswith("BULLISH_"): action="HOLD"
                if self.config.regime_aware and action=="SELL" and not regime.startswith("BEARISH_"): action="HOLD"
                signal_cache[(symbol,timeline[i])]=(action,float(signal.confidence),regime)
        cash=float(self.config.initial_capital); positions={}; trades=[]; curve=[]
        peak_equity=cash; day_key=None; day_start_equity=cash; daily_halt=False; dd_halt=False
        slip=self.config.slippage_pct_per_side/100; fee=self.config.fee_pct_per_side/100
        max_exposure=0.0; funding_applied_count=0; skipped={"position_limit":0,"exposure_limit":0,"daily_loss":0,"drawdown":0,"invalid_signal":0}
        regime_counts={}
        correlation_factors=[]; correlation_abs_values=[]; correlation_adjusted_entries=0; correlation_insufficient_entries=0

        def close_pos(symbol,raw_exit,stamp,reason):
            nonlocal cash
            p=positions.pop(symbol)
            exit_price=raw_exit*(1-slip if p.side=="LONG" else 1+slip)
            gross=((exit_price-p.entry_price) if p.side=="LONG" else (p.entry_price-exit_price))*p.quantity
            exit_fee=abs(exit_price*p.quantity)*fee; cash+=gross-exit_fee
            total_fee=p.entry_fee+exit_fee; net=gross-total_fee-p.funding_paid
            trades.append(ClosedTrade(symbol,p.side,p.entry_time.isoformat(),stamp.isoformat(),
                p.entry_price,exit_price,p.quantity,p.entry_notional,gross,total_fee,p.funding_paid,net,
                net/max(p.entry_notional,1e-12)*100,reason,p.decision_regime))

        for i,stamp in enumerate(timeline):
            bars={s:indexed[s].loc[stamp] for s in indexed}
            opens={s:float(bars[s].open) for s in bars}
            # Apply settled funding to positions that were already open before the settlement.
            for symbol in sorted(list(positions)):
                position=positions.get(symbol)
                if position is None: continue
                for event_stamp,rate in funding_by_bar.get((i,symbol),[]):
                    if event_stamp<=position.entry_time: continue
                    if event_stamp==stamp:
                        mark_proxy=opens[symbol]
                    elif i>0:
                        # Last price known at the start of the settlement interval; avoids future-bar look-ahead.
                        mark_proxy=float(indexed[symbol].loc[timeline[i-1]].open)
                    else:
                        mark_proxy=opens[symbol]
                    payment=position.quantity*mark_proxy*rate*(1.0 if position.side=="LONG" else -1.0)
                    cash-=payment
                    position.funding_paid+=payment
                    funding_applied_count+=1
            if stamp.date().isoformat()!=day_key:
                day_key=stamp.date().isoformat(); day_start_equity=_equity(cash,positions,opens); daily_halt=False
            # Existing positions: gap-aware, conservative stop-first OHLC exits.
            for symbol in sorted(list(positions)):
                p=positions[symbol]; b=bars[symbol]; o,h,l=float(b.open),float(b.high),float(b.low)
                if p.side=="LONG":
                    if o<=p.stop_price: close_pos(symbol,o,stamp,"STOP_GAP")
                    elif o>=p.target_price: close_pos(symbol,o,stamp,"TAKE_PROFIT_GAP")
                    elif l<=p.stop_price: close_pos(symbol,p.stop_price,stamp,"STOP_LOSS")
                    elif h>=p.target_price: close_pos(symbol,p.target_price,stamp,"TAKE_PROFIT")
                else:
                    if o>=p.stop_price: close_pos(symbol,o,stamp,"STOP_GAP")
                    elif o<=p.target_price: close_pos(symbol,o,stamp,"TAKE_PROFIT_GAP")
                    elif h>=p.stop_price: close_pos(symbol,p.stop_price,stamp,"STOP_LOSS")
                    elif l<=p.target_price: close_pos(symbol,p.target_price,stamp,"TAKE_PROFIT")
            # Opposite signals close remaining positions at the next open.
            for symbol in sorted(list(positions)):
                action=signal_cache.get((symbol,stamp),("HOLD",0.0,"UNKNOWN"))[0]; p=positions[symbol]
                if (p.side=="LONG" and action=="SELL") or (p.side=="SHORT" and action=="BUY"):
                    close_pos(symbol,opens[symbol],stamp,"OPPOSITE_SIGNAL")
            candidates=[]
            for symbol in sorted(indexed):
                action,confidence,regime=signal_cache.get((symbol,stamp),("HOLD",0.0,"UNKNOWN"))
                if action in ("BUY","SELL") and symbol not in positions: candidates.append((confidence,symbol,action,regime))
            candidates.sort(key=lambda x:(-x[0],x[1]))
            for confidence,symbol,action,regime in candidates:
                if stamp<start: continue
                if dd_halt: skipped["drawdown"]+=1; continue
                equity_now=_equity(cash,positions,opens)
                if equity_now<=0: dd_halt=True; skipped["drawdown"]+=1; continue
                if equity_now<=day_start_equity*(1-self.config.daily_loss_limit_pct): daily_halt=True
                if daily_halt: skipped["daily_loss"]+=1; continue
                if len(positions)>=self.config.max_positions: skipped["position_limit"]+=1; continue
                b=bars[symbol]; reference=float(b.open)
                prev=indexed[symbol].loc[timeline[i-1]] if i>0 else None
                atr=float(prev.atr_14) if prev is not None else float("nan")
                if not math.isfinite(atr) or atr<=0: skipped["invalid_signal"]+=1; continue
                side="LONG" if action=="BUY" else "SHORT"
                stop=reference-atr*self.config.stop_loss_atr if side=="LONG" else reference+atr*self.config.stop_loss_atr
                target=reference+atr*self.config.take_profit_atr if side=="LONG" else reference-atr*self.config.take_profit_atr
                entry=reference*(1+slip if side=="LONG" else 1-slip)
                stop_exec=stop*(1-slip if side=="LONG" else 1+slip)
                unit_risk=abs(entry-stop_exec)+(abs(entry)+abs(stop_exec))*fee
                if not math.isfinite(unit_risk) or unit_risk<=0: skipped["invalid_signal"]+=1; continue
                risk_qty=equity_now*self.config.risk_per_trade/unit_risk
                correlation_factor=1.0
                if self.config.correlation_aware_sizing and positions:
                    cutoff=timeline[i-1] if i>0 else None
                    hist=synchronized_returns.loc[:cutoff].tail(self.config.correlation_lookback) if cutoff is not None else synchronized_returns.iloc[0:0]
                    pair_corrs=[]
                    if len(hist)>=self.config.correlation_lookback and symbol in hist.columns:
                        candidate_returns=hist[symbol].to_numpy(dtype=float)
                        candidate_sign=1.0 if side=="LONG" else -1.0
                        for active_symbol in sorted(positions):
                            active_returns=hist[active_symbol].to_numpy(dtype=float)
                            if np.std(candidate_returns)>0 and np.std(active_returns)>0:
                                rho=float(np.corrcoef(candidate_returns,active_returns)[0,1])
                                if math.isfinite(rho):
                                    correlation_abs_values.append(abs(rho))
                                    active_sign=1.0 if positions[active_symbol].side=="LONG" else -1.0
                                    pair_corrs.append(max(0.0,rho*candidate_sign*active_sign))
                    if len(pair_corrs)==len(positions):
                        correlation_factor=max(0.25,1.0/math.sqrt(1.0+sum(r*r for r in pair_corrs)))
                        if correlation_factor<0.999999: correlation_adjusted_entries+=1
                    else:
                        correlation_insufficient_entries+=1
                correlation_factors.append(correlation_factor)
                entry_cost_per_unit=abs(entry-reference)+abs(entry)*fee
                pos_qty=self.config.max_position_pct*equity_now/(reference+self.config.max_position_pct*entry_cost_per_unit)
                used=sum(p.quantity*opens[p.symbol] for p in positions.values())
                exposure_qty=max(0,equity_now*self.config.max_total_exposure_pct-used)/(reference+self.config.max_total_exposure_pct*entry_cost_per_unit)
                qty=min(risk_qty*correlation_factor,pos_qty*correlation_factor,exposure_qty*correlation_factor)
                if qty<=0: skipped["exposure_limit"]+=1; continue
                notional=qty*reference; entry_fee=abs(entry*qty)*fee; cash-=entry_fee
                positions[symbol]=Position(symbol,side,qty,stamp,entry,reference,stop,target,entry_fee,notional,regime)
                regime_counts[regime]=regime_counts.get(regime,0)+1
                # Check entry candle too; if both levels touch, stop wins.
                if side=="LONG":
                    if float(b.low)<=stop: close_pos(symbol,stop,stamp,"ENTRY_BAR_STOP")
                    elif float(b.high)>=target: close_pos(symbol,target,stamp,"ENTRY_BAR_TARGET")
                else:
                    if float(b.high)>=stop: close_pos(symbol,stop,stamp,"ENTRY_BAR_STOP")
                    elif float(b.low)<=target: close_pos(symbol,target,stamp,"ENTRY_BAR_TARGET")
            closes={s:float(bars[s].close) for s in bars}; eq=_equity(cash,positions,closes)
            peak_equity=max(peak_equity,eq)
            if (peak_equity-eq)/max(peak_equity,1e-12)>=self.config.max_drawdown_pct: dd_halt=True
            exposure=sum(p.quantity*closes[p.symbol] for p in positions.values())
            exposure_pct=exposure/max(eq,1e-12)*100; max_exposure=max(max_exposure,exposure_pct)
            if stamp >= start:
                curve.append({"timestamp":stamp.isoformat(),"equity":eq,"cash":cash,
                    "open_positions":len(positions),"exposure_pct":exposure_pct})
        final_stamp=timeline[-1]
        for symbol in sorted(list(positions)):
            close_pos(symbol,float(indexed[symbol].loc[final_stamp].close),final_stamp,"END_OF_TEST")
        final_equity=cash
        if curve:
            curve[-1].update({"equity":final_equity,"cash":cash,"open_positions":0,"exposure_pct":0.0})
        bars_year={"1m":525600,"5m":105120,"15m":35040,"30m":17520,"1h":8760,"4h":2190,"1d":365}.get(timeframe,8760)
        metrics=_metrics(curve,trades,self.config.initial_capital,bars_year)
        by_symbol={}
        for s in sorted(indexed):
            items=[t for t in trades if t.symbol==s]
            by_symbol[s]={"trades":len(items),"net_pnl":round(sum(t.net_pnl for t in items),8),"fees":round(sum(t.fees for t in items),8),"funding_paid":round(sum(t.funding_paid for t in items),8)}
        by_regime={}
        for r in sorted({t.decision_regime for t in trades}):
            items=[t for t in trades if t.decision_regime==r]
            by_regime[r]={"trades":len(items),"net_pnl":round(sum(t.net_pnl for t in items),8)}
        return {"status":"COMPLETE","research_only":True,"execution_enabled":False,"trading_enabled":False,
            "timeframe":timeframe,"config":asdict(self.config),"metrics":metrics,
            "max_observed_exposure_pct":round(max_exposure,4),"skipped_entries":skipped,
            "correlation_sizing":{"enabled":self.config.correlation_aware_sizing,"lookback_returns":self.config.correlation_lookback,
                "adjusted_entries":correlation_adjusted_entries,"insufficient_history_entries":correlation_insufficient_entries,
                "mean_size_factor":round(float(np.mean(correlation_factors)),6) if correlation_factors else 1.0,
                "minimum_size_factor":round(float(np.min(correlation_factors)),6) if correlation_factors else 1.0,
                "mean_absolute_pair_correlation":round(float(np.mean(correlation_abs_values)),6) if correlation_abs_values else None,
                "maximum_absolute_pair_correlation":round(float(np.max(correlation_abs_values)),6) if correlation_abs_values else None,
                "method":"candidate size multiplied by 1/sqrt(1+sum(max(0,rho*side_sign_product)^2)); synchronized returns through prior closed candle only; insufficient history means no adjustment"},
            "entry_regime_counts":regime_counts,"by_symbol":by_symbol,"by_regime":by_regime,
            "funding":{"events_available":funding_event_count,"events_applied":funding_applied_count,"trades_with_funding":sum(1 for t in trades if t.funding_paid!=0),"net_paid_usd":round(sum(t.funding_paid for t in trades),8),"mark_price_method":"previous synchronized candle open for intra-interval events; current open for exact-boundary events"},
            "equity_curve":curve,"trades":[asdict(t) for t in trades],
            "data":{"symbols":sorted(indexed),"synchronized_bars":len(timeline),
                "start":timeline[0].isoformat(),"end":timeline[-1].isoformat(),
                "trade_start":start.isoformat(),"trade_end":end.isoformat()},
            "limitations":["Only timestamp intersection across symbols is simulated; non-synchronized candles are excluded.",
                "OHLCV cannot resolve intrabar ordering; stop-loss is conservatively prioritized over take-profit.",
                "Funding is applied only when historical settlement rates are supplied; intra-interval notional uses the prior candle open as a no-look-ahead mark proxy.",
                "No order-book depth, liquidation engine, partial fills, borrow costs or exchange risk-tier rules are modeled.",
                "Exposure caps are not leverage; margin calls and liquidation are not modeled.",
                "Exposure caps constrain new entries; marked exposure can exceed the configured cap after adverse price moves or equity drawdown.",
                "Signals use the previous synchronized closed candle and fill at the next candle open."]}

def load_feature_frames(db_path=DEFAULT_DB,symbols=DEFAULT_SYMBOLS,timeframe="1h",*,now=None):
    frames,quality={},{}
    for symbol in symbols:
        candles,meta=load_closed_feed_candles(db_path,symbol,timeframe,now=now)
        if len(candles)<130: raise ValueError(f"{symbol} {timeframe}: need 130 closed candles, found {len(candles)}")
        frames[symbol]=_build_features(candles,fast_period=9,slow_period=21,atr_period=14); quality[symbol]=meta
    return frames,quality

def run_walk_forward(frames,*,timeframe="1h",config=None,folds=3,initial_train_fraction=0.55,funding_rates=None):
    if not 2<=folds<=5 or not 0.50<=initial_train_fraction<=0.80: raise ValueError("invalid walk-forward settings")
    common=sorted(set.intersection(*(set(pd.to_datetime(f.timestamp,utc=True)) for f in frames.values())))
    first=int(len(common)*initial_train_fraction); width=(len(common)-first)/folds; results=[]
    for k in range(folds):
        a=first+int(k*width); b=len(common) if k==folds-1 else first+int((k+1)*width)
        if b-a<3: raise ValueError("walk-forward fold too short")
        result=PortfolioSimulator(config).run(frames,timeframe=timeframe,trade_start=common[a],trade_end=common[b-1],funding_rates=funding_rates)
        results.append({"fold":k+1,"oos_start":common[a].isoformat(),"oos_end":common[b-1].isoformat(),"metrics":result["metrics"]})
    rets=[x["metrics"]["total_return_pct"] for x in results]; dds=[x["metrics"]["max_drawdown_pct"] for x in results]
    return {"folds":results,"median_oos_return_pct":float(np.median(rets)),
        "median_oos_drawdown_pct":float(np.median(dds)),"positive_return_folds":sum(x>0 for x in rets),
        "method":"disjoint chronological OOS folds; portfolio reset per fold; preceding data used only for signal warm-up"}

def run_stress_scenarios(frames,*,timeframe="1h",base=None,funding_rates=None):
    base=base or PortfolioConfig()
    configs={"baseline":base,
        "double_costs":PortfolioConfig(**{**asdict(base),"fee_pct_per_side":base.fee_pct_per_side*2,"slippage_pct_per_side":base.slippage_pct_per_side*2}),
        "high_friction":PortfolioConfig(**{**asdict(base),"fee_pct_per_side":max(base.fee_pct_per_side,0.20),"slippage_pct_per_side":max(base.slippage_pct_per_side,0.15)}),
        "low_liquidity":PortfolioConfig(**{**asdict(base),"slippage_pct_per_side":max(base.slippage_pct_per_side,0.50)}),
        "half_exposure":PortfolioConfig(**{**asdict(base),"max_position_pct":base.max_position_pct/2,"max_total_exposure_pct":base.max_total_exposure_pct/2})}
    baseline_result=PortfolioSimulator(base).run(frames,timeframe=timeframe,funding_rates=funding_rates)
    out={"baseline":baseline_result["metrics"]}
    for name,cfg in configs.items():
        if name!="baseline":
            out[name]=PortfolioSimulator(cfg).run(frames,timeframe=timeframe,funding_rates=funding_rates)["metrics"]
    # Shock all assets together at a timestamp where the baseline portfolio is exposed.
    active=[row for row in baseline_result["equity_curve"] if row["open_positions"]>0]
    if active:
        shock_time=pd.Timestamp(active[len(active)//2]["timestamp"])
        shocked={s:f.copy() for s,f in frames.items()}
        for f in shocked.values():
            f["timestamp"]=pd.to_datetime(f.timestamp,utc=True)
            mask=f.timestamp>=shock_time
            f.loc[mask,["open","high","low","close","atr_14"]]=f.loc[mask,["open","high","low","close","atr_14"]]*0.96
        out["correlated_4pct_gap_shock"]=PortfolioSimulator(base).run(shocked,timeframe=timeframe,funding_rates=funding_rates)["metrics"]
    return out

def write_report(payload,output_dir=DEFAULT_OUTPUT):
    directory=Path(output_dir); directory.mkdir(parents=True,exist_ok=True)
    jp=directory/"portfolio_simulator_latest.json"; mp=directory/"portfolio_simulator_latest.md"
    jp.write_text(json.dumps(payload,indent=2,ensure_ascii=False,allow_nan=False)+"\n",encoding="utf-8")
    lines=["# ATLAS Concurrent Portfolio Simulation","",f"Generated: {payload['generated_at']} | Status: {payload['status']}","",
        "> Research only. No live or paper orders are created.","","## Portfolio metrics","","| Metric | Value |","|:--|--:|"]
    lines += [f"| {k} | {v} |" for k,v in payload["metrics"].items()]
    lines += ["","## Funding",json.dumps(payload.get("funding_quality",{}),indent=2),json.dumps(payload.get("funding_simulation",{}),indent=2),"","## Walk-forward",f"Median OOS return: {payload['walk_forward']['median_oos_return_pct']}%",
        f"Median OOS drawdown: {payload['walk_forward']['median_oos_drawdown_pct']}%","","## Correlation-aware sizing experiment",json.dumps(payload.get("correlation_sizing_comparison",{}),indent=2),"","## Research readiness gate",
        f"Status: **{payload.get('readiness_gate',{}).get('status','UNAVAILABLE')}**",
        f"Passed checks: {payload.get('readiness_gate',{}).get('passed_checks',0)}/{payload.get('readiness_gate',{}).get('total_checks',0)}",
        "Blocking reasons: " + ", ".join(payload.get("readiness_gate",{}).get("blocking_reasons",[])),
        "Live trading authorized: **False**", "","## Correlation risk",json.dumps(payload.get("correlation_risk",{}),indent=2),"","## Stress scenarios",
        "| Scenario | Return | Max DD | Trades |","|:--|--:|--:|--:|"]
    for name,item in payload["stress_scenarios"].items():
        lines.append(f"| {name} | {item['total_return_pct']}% | {item['max_drawdown_pct']}% | {item['total_trades']} |")
    lines += ["","## Data quality","",json.dumps(payload["data_quality"],indent=2),"","## Warnings",*[f"- {x}" for x in payload.get("warnings",[])],"","## Limitations",*[f"- {x}" for x in payload["limitations"]],""]
    mp.write_text("\n".join(lines),encoding="utf-8")
    return jp,mp

def main(argv=None):
    p=argparse.ArgumentParser(description="Research-only concurrent multi-asset portfolio simulator")
    p.add_argument("--db",default=str(DEFAULT_DB)); p.add_argument("--symbols",default=",".join(DEFAULT_SYMBOLS))
    p.add_argument("--timeframe",default="1h",choices=DEFAULT_TIMEFRAMES); p.add_argument("--capital",type=float,default=10000)
    p.add_argument("--risk",type=float,default=0.01); p.add_argument("--max-positions",type=int,default=3)
    p.add_argument("--fee-pct",type=float,default=0.10); p.add_argument("--slippage-pct",type=float,default=0.05)
    p.add_argument("--funding-db",default=str(Path(__file__).resolve().parents[2]/"data"/"derivatives"/"funding_history.sqlite"))
    p.add_argument("--no-regime-gate",action="store_true"); p.add_argument("--output-dir",default=str(DEFAULT_OUTPUT))
    a=p.parse_args(argv); symbols=tuple(x.strip().upper() for x in a.symbols.split(",") if x.strip())
    cfg=PortfolioConfig(initial_capital=a.capital,risk_per_trade=a.risk,max_positions=a.max_positions,
        fee_pct_per_side=a.fee_pct,slippage_pct_per_side=a.slippage_pct,regime_aware=not a.no_regime_gate)
    frames,quality=load_feature_frames(a.db,symbols,a.timeframe)
    from app.analysis.portfolio_readiness import build_correlation_risk, evaluate_portfolio_readiness
    correlation_risk=build_correlation_risk(frames)
    from app.market.funding_history import assess_funding_coverage, load_funding_history
    funding_rates,funding_quality=load_funding_history(a.funding_db,symbols)
    result=PortfolioSimulator(cfg).run(frames,timeframe=a.timeframe,funding_rates=funding_rates)
    bar_tolerance={"1h":3600,"4h":14400,"1d":86400}.get(a.timeframe,3600)
    funding_quality=assess_funding_coverage(funding_quality,symbols,result["data"]["start"],result["data"]["end"],bar_tolerance_seconds=bar_tolerance)
    wf=run_walk_forward(frames,timeframe=a.timeframe,config=cfg,funding_rates=funding_rates)
    corr_cfg=PortfolioConfig(**{**asdict(cfg),"correlation_aware_sizing":True})
    corr_result=PortfolioSimulator(corr_cfg).run(frames,timeframe=a.timeframe,funding_rates=funding_rates)
    corr_wf=run_walk_forward(frames,timeframe=a.timeframe,config=corr_cfg,funding_rates=funding_rates)
    correlation_sizing_comparison={"baseline_metrics":result["metrics"],"correlation_aware_metrics":corr_result["metrics"],
        "return_delta_pct_points":round(corr_result["metrics"]["total_return_pct"]-result["metrics"]["total_return_pct"],6),
        "drawdown_delta_pct_points":round(corr_result["metrics"]["max_drawdown_pct"]-result["metrics"]["max_drawdown_pct"],6),
        "trade_count_delta":corr_result["metrics"]["total_trades"]-result["metrics"]["total_trades"],
        "baseline_walk_forward":wf,
        "correlation_aware_walk_forward":corr_wf,
        "baseline_walk_forward_median_return_pct":wf["median_oos_return_pct"],
        "correlation_aware_walk_forward_median_return_pct":corr_wf["median_oos_return_pct"],
        "correlation_aware_walk_forward_positive_folds":corr_wf["positive_return_folds"],
        "diagnostics":corr_result["correlation_sizing"],"research_only":True,"execution_enabled":False}
    stress=run_stress_scenarios(frames,timeframe=a.timeframe,base=cfg,funding_rates=funding_rates)
    quality_warnings=[f"{s}: {q['data_quality']} quality; {q['missing_intervals']} estimated missing intervals." for s,q in quality.items() if q.get("data_quality")!="GOOD"]
    funding_warnings=[] if funding_quality["status"]=="HEALTHY" else [f"Funding history coverage is {funding_quality['status']} for {', '.join(funding_quality.get('coverage_incomplete_symbols', [])) or 'the selected universe'}; trades in uncovered windows may omit settlement costs."]
    payload={"schema_version":1,"generated_at":datetime.now(timezone.utc).isoformat(),"status":"PARTIAL" if quality_warnings or funding_warnings else "HEALTHY",
        "source":"isolated public market_feed.sqlite and Gate.io settled funding history (SQLite read-only)","trading_enabled":False,"execution_enabled":False,
        "settings":asdict(cfg),"metrics":result["metrics"],"walk_forward":wf,"stress_scenarios":stress,
        "correlation_sizing_comparison":correlation_sizing_comparison,
        "funding_quality":funding_quality,"funding_simulation":result["funding"],
        "data_quality":quality,"correlation_risk":correlation_risk,
        "portfolio":{k:v for k,v in result.items() if k not in ("equity_curve","trades")},
        "equity_curve":result["equity_curve"],"trades":result["trades"],"warnings":quality_warnings+funding_warnings,
        "limitations":result["limitations"]}
    payload["readiness_gate"]=evaluate_portfolio_readiness(payload)
    jp,mp=write_report(payload,a.output_dir)
    print(json.dumps({"status":payload["status"],"metrics":payload["metrics"],
        "walk_forward_median_return_pct":wf["median_oos_return_pct"],"reports":[str(jp),str(mp)],
        "trading_enabled":False},indent=2))
    return 0
if __name__=="__main__": raise SystemExit(main())
