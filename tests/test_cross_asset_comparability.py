import pandas as pd
import pytest
from app.analysis.cross_asset_comparability import AssetMarketConvention,validate_cross_asset_comparability,normalize_close_prices,align_normalized_prices
def spec(symbol="BTC",**kw):
 d=dict(symbol=symbol,asset_class="CRYPTO",quote_currency="USD",canonical_unit="BTC",timeframe="1h"); d.update(kw); return AssetMarketConvention(**d)
def test_comparable(): assert validate_cross_asset_comparability([spec(),spec("B")]).status=="COMPARABLE"
def test_unit_difference_only_blocks_price_levels():
 r=validate_cross_asset_comparability([spec(),spec("XAU",asset_class="GOLD",canonical_unit="oz")]); assert r.return_comparison_ready and not r.price_level_comparison_ready
def test_session_difference_review():
 r=validate_cross_asset_comparability([spec(),spec("SPY",asset_class="STOCKS",canonical_unit="share",calendar_id="XNYS",session_type="session",session_open="09:30",session_close="16:00",active_weekdays=(0,1,2,3,4))]); assert r.status=="REVIEW_REQUIRED"
def test_fx_metadata_required(): assert not validate_cross_asset_comparability([spec(),spec("EUR",quote_currency="EUR")]).return_comparison_ready
@pytest.mark.parametrize("kw",[{"timeframe":"4h"},{"timezone":"Mars/Olympus"},{"quoted_quantity":0},{"session_type":"session","session_open":"9:30","session_close":"16:00"},{"active_weekdays":(0,0)}])
def test_bad_metadata_blocks(kw): assert validate_cross_asset_comparability([spec(),spec("BAD",**kw)]).status=="BLOCKED"
def test_normalization_fx_and_unit():
 ts=pd.date_range("2026-01-01",periods=3,freq="h",tz="UTC"); f=pd.DataFrame({"timestamp":ts,"close":[100,110,120]})
 s=spec("GOLD",quote_currency="EUR",canonical_unit="oz",asset_class="GOLD",quoted_quantity=2)
 assert normalize_close_prices(f,s,fx_rate_to_target=pd.Series([1.1,1.2,1.3],index=ts)).tolist()==pytest.approx([55,66,78])
def test_fx_series_must_cover_all_timestamps():
 ts=pd.date_range("2026-01-01",periods=3,freq="h",tz="UTC"); f=pd.DataFrame({"timestamp":ts,"close":[1,2,3]})
 with pytest.raises(ValueError,match="cover every source"): normalize_close_prices(f,spec("EUR",quote_currency="EUR"),fx_rate_to_target=pd.Series([1,1],index=ts[:2]))
def test_alignment_exact_join_reports_drops():
 ts=pd.date_range("2026-01-01",periods=40,freq="h",tz="UTC"); a=pd.Series(range(100,140),index=ts); b=pd.Series(range(200,238),index=ts.delete([5,8]))
 r=align_normalized_prices({"A":a,"B":b},minimum_aligned_returns=30); assert len(r.aligned_prices)==38 and r.dropped_observations=={"A":2,"B":0}
def test_alignment_insufficient_and_invalid():
 ts=pd.date_range("2026-01-01",periods=4,freq="h",tz="UTC")
 with pytest.raises(ValueError,match="insufficient"): align_normalized_prices({"A":pd.Series([1,2,3,4],index=ts),"B":pd.Series([1,2,3,4],index=ts)},minimum_aligned_returns=5)
 with pytest.raises(ValueError,match="finite and positive"): align_normalized_prices({"A":pd.Series([1,0,3,4],index=ts),"B":pd.Series([1,2,3,4],index=ts)},minimum_aligned_returns=2)
