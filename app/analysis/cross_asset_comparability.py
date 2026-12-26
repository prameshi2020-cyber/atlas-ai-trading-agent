from __future__ import annotations
from dataclasses import dataclass
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import math
import pandas as pd

@dataclass(frozen=True,slots=True)
class AssetMarketConvention:
    symbol:str
    asset_class:str
    quote_currency:str
    canonical_unit:str
    timeframe:str
    timezone:str="UTC"
    calendar_id:str="24x7"
    session_type:str="continuous"
    session_open:str|None=None
    session_close:str|None=None
    active_weekdays:tuple[int,...]=(0,1,2,3,4,5,6)
    quoted_quantity:float=1.0

@dataclass(frozen=True,slots=True)
class ComparabilityReport:
    status:str
    target_currency:str
    symbols:tuple[str,...]
    return_comparison_ready:bool
    price_level_comparison_ready:bool
    hard_failures:tuple[str,...]
    warnings:tuple[str,...]
    checks:tuple[dict[str,Any],...]
    def to_dict(self):
        return {"status":self.status,"target_currency":self.target_currency,"symbols":list(self.symbols),
        "return_comparison_ready":self.return_comparison_ready,"price_level_comparison_ready":self.price_level_comparison_ready,
        "hard_failures":list(self.hard_failures),"warnings":list(self.warnings),"checks":list(self.checks),
        "advisory_only":True,"execution_authority":"none"}

@dataclass(frozen=True,slots=True)
class CrossAssetAlignmentResult:
    aligned_prices:pd.DataFrame
    aligned_returns_pct:pd.DataFrame
    common_start:datetime
    common_end:datetime
    dropped_observations:dict[str,int]
    interval_gaps:dict[str,int]
    def to_dict(self):
        return {"symbols":list(self.aligned_prices.columns),"aligned_price_rows":len(self.aligned_prices),
        "aligned_return_rows":len(self.aligned_returns_pct),"common_start":self.common_start.isoformat(),
        "common_end":self.common_end.isoformat(),"dropped_observations":self.dropped_observations,
        "interval_gaps":self.interval_gaps,"alignment":"exact UTC timestamp inner join; no forward fill",
        "advisory_only":True,"execution_authority":"none"}

def _text(x): return isinstance(x,str) and bool(x.strip())
def _pos(x): return isinstance(x,(int,float)) and not isinstance(x,bool) and math.isfinite(float(x)) and x>0
def _clock(x):
    if not isinstance(x,str) or len(x)!=5 or x[2]!=":": return False
    try: h,m=map(int,x.split(":"))
    except ValueError: return False
    return 0<=h<=23 and 0<=m<=59

def validate_cross_asset_comparability(conventions:list[AssetMarketConvention]|tuple[AssetMarketConvention,...],*,target_currency="USD"):
    if not isinstance(conventions,(list,tuple)) or len(conventions)<2: raise ValueError("at least two conventions required")
    if not _text(target_currency): raise ValueError("target_currency must be non-empty")
    if not all(isinstance(x,AssetMarketConvention) for x in conventions): raise TypeError("invalid convention type")
    bad=[]; warn=[]; checks=[]
    def ck(k,ok,msg,warning=False):
        checks.append({"id":k,"passed":bool(ok),"detail":msg})
        if not ok: (warn if warning else bad).append(f"{k}: {msg}")
    syms=[x.symbol.strip().upper() if _text(x.symbol) else "" for x in conventions]
    ck("unique_symbols",all(syms) and len(set(syms))==len(syms),"symbols must be non-empty and unique")
    currencies=[x.quote_currency.strip().upper() if _text(x.quote_currency) else "" for x in conventions]
    ck("quote_currencies",all(currencies),"quote currency required")
    target=target_currency.strip().upper(); missing=sorted({c for c in currencies if c and c!=target})
    ck("fx_conversion_metadata",not missing,f"explicit FX conversion to {target} required for {', '.join(missing)}",True)
    tfs={x.timeframe for x in conventions}
    ck("common_timeframe",all(_text(x) for x in tfs) and len(tfs)==1,"same declared timeframe required")
    for x in conventions:
        s=x.symbol or "unknown"
        try: ZoneInfo(x.timezone); tz=True
        except (ZoneInfoNotFoundError,TypeError): tz=False
        ck(f"timezone:{s}",tz,"valid IANA timezone required")
        ck(f"unit:{s}",_text(x.canonical_unit),"canonical unit required")
        ck(f"quantity:{s}",_pos(x.quoted_quantity),"quoted quantity must be positive finite")
        ck(f"calendar:{s}",_text(x.calendar_id),"calendar ID required")
        ck(f"session:{s}",x.session_type in {"continuous","session"},"session type invalid")
        days=isinstance(x.active_weekdays,tuple) and bool(x.active_weekdays) and all(isinstance(d,int) and not isinstance(d,bool) and 0<=d<=6 for d in x.active_weekdays) and len(set(x.active_weekdays))==len(x.active_weekdays)
        ck(f"weekdays:{s}",days,"unique ISO weekdays 0..6 required")
        if x.session_type=="session": ck(f"hours:{s}",_clock(x.session_open) and _clock(x.session_close),"valid HH:MM session hours required")
        else: ck(f"hours:{s}",x.session_open is None and x.session_close is None,"continuous market must not declare session hours")
    if len({x.calendar_id for x in conventions})>1 or len({x.session_type for x in conventions})>1 or len({tuple(sorted(x.active_weekdays)) for x in conventions})>1:
        warn.append("market_calendar_mismatch: different calendars, sessions, or weekdays require review and exact timestamp alignment")
    units={x.canonical_unit.strip().lower() for x in conventions if _text(x.canonical_unit)}
    if len(units)>1: warn.append("price_level_units: different canonical units permit return comparison, not price-level comparison")
    ready=not bad and not missing; levels=ready and len(units)==1
    status="BLOCKED" if bad else ("REVIEW_REQUIRED" if warn else "COMPARABLE")
    return ComparabilityReport(status,target,tuple(syms),ready,levels,tuple(bad),tuple(warn),tuple(checks))

def normalize_close_prices(frame:pd.DataFrame,convention:AssetMarketConvention,*,target_currency="USD",fx_rate_to_target:float|pd.Series|None=None)->pd.Series:
    if not isinstance(frame,pd.DataFrame): raise TypeError("frame must be DataFrame")
    if not isinstance(convention,AssetMarketConvention): raise TypeError("invalid convention")
    if {"timestamp","close"}-set(frame.columns): raise ValueError("timestamp and close required")
    if not _pos(convention.quoted_quantity): raise ValueError("quoted_quantity must be positive finite")
    target=target_currency.strip().upper(); quote=convention.quote_currency.strip().upper()
    if not target or not quote: raise ValueError("currencies must be non-empty")
    ts=pd.to_datetime(frame["timestamp"],utc=True,errors="coerce")
    if ts.isna().any() or ts.duplicated().any() or not ts.is_monotonic_increasing: raise ValueError("timestamps must be valid, unique, strictly increasing")
    close=pd.to_numeric(frame["close"],errors="coerce")
    if close.isna().any() or not close.map(_pos).all(): raise ValueError("close prices must be finite and positive")
    idx=pd.DatetimeIndex(ts)
    if quote==target:
        if fx_rate_to_target is not None: raise ValueError("omit FX when quote currency equals target")
        fx=pd.Series(1.0,index=idx)
    elif isinstance(fx_rate_to_target,pd.Series):
        f=fx_rate_to_target.copy(); f.index=pd.to_datetime(f.index,utc=True,errors="coerce")
        if f.index.isna().any() or f.index.duplicated().any(): raise ValueError("FX timestamps invalid or duplicated")
        fx=pd.to_numeric(f,errors="coerce").reindex(idx)
        if fx.isna().any() or not fx.map(_pos).all(): raise ValueError("FX series must cover every source timestamp with positive rates")
    elif _pos(fx_rate_to_target): fx=pd.Series(float(fx_rate_to_target),index=idx)
    else: raise ValueError(f"positive FX conversion to {target} required for {quote}")
    out=pd.Series(close.to_numpy(dtype=float)*fx.to_numpy(dtype=float)/float(convention.quoted_quantity),index=idx,name=convention.symbol)
    if not out.map(_pos).all(): raise ValueError("normalized prices must be finite and positive")
    return out

def align_normalized_prices(prices_by_symbol:Mapping[str,pd.Series],*,minimum_aligned_returns=30)->CrossAssetAlignmentResult:
    if not isinstance(prices_by_symbol,Mapping) or len(prices_by_symbol)<2: raise ValueError("at least two series required")
    if isinstance(minimum_aligned_returns,bool) or not isinstance(minimum_aligned_returns,int) or minimum_aligned_returns<1: raise ValueError("minimum_aligned_returns must be integer >= 1")
    prepared={}; counts={}
    for raw,series in prices_by_symbol.items():
        sym=raw.strip().upper() if isinstance(raw,str) else ""
        if not sym or sym in prepared: raise ValueError("unique non-empty symbols required")
        if not isinstance(series,pd.Series) or series.empty: raise TypeError("each input must be non-empty Series")
        idx=pd.to_datetime(series.index,utc=True,errors="coerce"); vals=pd.to_numeric(series,errors="coerce")
        if idx.isna().any() or idx.duplicated().any() or not idx.is_monotonic_increasing: raise ValueError(f"{sym} timestamps invalid")
        if vals.isna().any() or not vals.map(_pos).all(): raise ValueError(f"{sym} prices must be finite and positive")
        prepared[sym]=pd.Series(vals.to_numpy(dtype=float),index=pd.DatetimeIndex(idx),name=sym); counts[sym]=len(series)
    prices=pd.concat(list(prepared.values()),axis=1,join="inner").dropna().sort_index()
    if len(prices)<minimum_aligned_returns+1: raise ValueError("insufficient exact timestamp overlap")
    returns=prices.pct_change(fill_method=None).iloc[1:]*100
    if returns.empty or not returns.map(math.isfinite).all().all(): raise ValueError("aligned returns empty or non-finite")
    d=prices.index.to_series().diff().dropna(); gaps=int((d>d.median()*1.5).sum()) if len(d) else 0
    return CrossAssetAlignmentResult(prices,returns,prices.index[0].to_pydatetime(),prices.index[-1].to_pydatetime(),
       {s:counts[s]-len(prices) for s in prices.columns},{s:gaps for s in prices.columns})
