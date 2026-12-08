"""Audited Origin First Touch 54-feature schema; clean-room formulas.

Feature names and numeric formula definitions follow upstream test_new_symbols.py.
The independent Highlander engine is used for level-state features. H4 inputs
are restricted to complete groups of four closed H1 bars to prevent lookahead.
"""
import numpy as np
import pandas as pd
from strategy_engine import validate_ohlcv, true_range
from highlander_levels import run_highlander_levels, level_state_at

CAT_FEATURES = ["direction","session","htf_trend","btc_trend","day"]
NUM_FEATURES = [
"bars_to_activation","atr_pct_at_act","atr_pct_at_eng","rng_pct","stop_pct",
"tp1618_pct","rng_to_atr","vol_ratio","hour","month","htf_aligned",
"support_present","support_dist_pct","support_dist_atr","support_is_origin",
"support_confirmed","support_dir_matches","resistance_present",
"resistance_dist_pct","resistance_dist_atr","resistance_is_origin",
"resistance_confirmed","confluence_score","body_pct","upper_wick_pct",
"lower_wick_pct","engulf_ratio","entry_1h_at_level","entry_1h_dist_atr",
"entry_1h_is_origin","entry_1h_is_ft","entry_1h_is_broken","entry_1h_dir_match",
"entry_4h_at_level","entry_4h_dist_atr","entry_4h_is_origin","entry_4h_is_ft",
"entry_4h_is_broken","entry_4h_dir_match","origin_1h_dist_atr",
"origin_1h_is_origin","origin_1h_is_ft","origin_1h_is_broken",
"origin_1h_dir_match","origin_4h_dist_atr","origin_4h_is_origin",
"origin_4h_is_ft","origin_4h_is_broken","origin_4h_dir_match"]
FEATURES=CAT_FEATURES+NUM_FEATURES
assert len(FEATURES)==54

def session_of(h):
    if h<7:return "Asia"
    if h<13:return "London"
    if h<17:return "NY-AM"
    if h<22:return "NY-PM"
    return "Off-hours"

def _atr(df):
    return true_range(df).rolling(14).mean()

def complete_h4(h1, asof):
    closed=h1.loc[h1.index+pd.Timedelta(hours=1)<=asof]
    rows=[]
    for t,g in closed.groupby(closed.index.floor("4h")):
        expected=pd.date_range(t,periods=4,freq="1h")
        if len(g)==4 and g.index.equals(expected):
            rows.append((t,{"open":g.open.iloc[0],"high":g.high.max(),"low":g.low.min(),
                            "close":g.close.iloc[-1],"volume":g.volume.sum()}))
    if not rows:return pd.DataFrame(columns=["open","high","low","close","volume"],index=pd.DatetimeIndex([],tz="UTC"))
    return pd.DataFrame([v for _,v in rows],index=pd.DatetimeIndex([t for t,_ in rows]))

def _sma_trend(df, period_hours, asof, labels):
    closed=df.loc[df.index+pd.Timedelta(hours=period_hours)<=asof]
    if len(closed)<50:return labels[2]
    a=closed.close.rolling(20).mean().iloc[-1];b=closed.close.rolling(50).mean().iloc[-1]
    return labels[0] if a>b else labels[1] if a<b else labels[2]

def _states(df, asof, hours, tick):
    prefix=df.loc[df.index+pd.Timedelta(hours=hours)<=asof]
    if len(prefix)<3:return []
    _,ev=run_highlander_levels(prefix,tick_size=tick,min_range_ticks=3)
    ids={e.level_id for e in ev}
    return [s for lid in ids if (s:=level_state_at(ev,lid,asof)) and s["alive"]]

def _nearest(df, asof, hours, price, is_long, tick):
    states=_states(df,asof,hours,tick)
    closed=df.loc[df.index+pd.Timedelta(hours=hours)<=asof]
    av=_atr(closed).iloc[-1] if len(closed)>=14 else np.nan
    av=float(av) if np.isfinite(av) and av>0 else abs(price)*.01 or 1
    allowed=[s for s in states if s["state"] in (1,2,3)]
    if not allowed:return (0,99.,0,0,0,0)
    s=min(allowed,key=lambda x:abs(x["price"]-price));d=round(abs(s["price"]-price)/av,3)
    return (int(d<=2),d,int(s["state"]==1),int(s["state"]==3),int(s["state"]==2),
            int((is_long and s["direction"]==1) or (not is_long and s["direction"]==-1)))

def _confluence(h1, act, direction, tick):
    closed=h1.loc[h1.index+pd.Timedelta(hours=1)<=act]
    if closed.empty:raise ValueError("No closed H1 bar at activation")
    p=float(closed.close.iloc[-1]);av=_atr(closed).iloc[-1]
    av=float(av) if np.isfinite(av) and av>0 else 1.
    states=[s for s in _states(h1,act,1,tick) if s["state"]!=2]
    above=sorted([s for s in states if s["price"]>p],key=lambda s:abs(s["price"]-p))
    below=sorted([s for s in states if s["price"]<=p],key=lambda s:abs(s["price"]-p))
    long=direction=="Long";sup=(below or [None])[0] if long else (above or [None])[0]
    res=(above or [None])[0] if long else (below or [None])[0]
    def vals(s):
        if s is None:return (99.,99.,0,0,0)
        diff=abs(s["price"]-p)
        return (diff/p*100 if p else 99.,diff/av,int(s["state"]==1),int(s["confirmed"]),
                int((long and s["direction"]==1) or (not long and s["direction"]==-1)))
    sp,sa,so,sc,sd=vals(sup);rp,ra,ro,rc,_=vals(res)
    score=int(sa<1)+so+sc+sd-int(res is not None and ra<1.5 and ro)
    return dict(support_present=int(sup is not None),support_dist_pct=round(sp,3),
      support_dist_atr=round(sa,3),support_is_origin=so,support_confirmed=sc,
      support_dir_matches=sd,resistance_present=int(res is not None),
      resistance_dist_pct=round(rp,3),resistance_dist_atr=round(ra,3),
      resistance_is_origin=ro,resistance_confirmed=rc,confluence_score=score)

def build_feature_row(trade, hourly, btc_4h, tick_size=None):
    h1=validate_ohlcv(hourly,"hourly")
    btc=btc_4h.copy()
    if not isinstance(btc.index,pd.DatetimeIndex) or btc.index.tz is None or str(btc.index.tz)!="UTC":
        raise ValueError("btc_4h index must be UTC-aware")
    eng=pd.Timestamp(trade["engulf_time"]);act=pd.Timestamp(trade["activation_time"])
    if eng.tz is None or act.tz is None or str(eng.tz)!="UTC" or str(act.tz)!="UTC" or act<eng+pd.Timedelta(hours=1):
        raise ValueError("invalid event times")
    i=h1.index.get_indexer([eng])[0]
    if i<1:raise ValueError("engulf candle missing")
    closed=h1.loc[h1.index+pd.Timedelta(hours=1)<=act]
    if closed.empty:raise ValueError("no completed H1 candle at activation")
    ai=h1.index.get_indexer([closed.index[-1]])[0]
    activation_bar_index=int(h1.index.searchsorted(act.floor("h"),side="right")-1)
    if ai<i or activation_bar_index<i:raise ValueError("activation before engulf close")
    prev,e,ab=h1.iloc[i-1],h1.iloc[i],h1.iloc[ai]
    a=_atr(h1);ae=float(a.iloc[i]);aa=float(a.iloc[ai])
    if not np.isfinite(ae) or not np.isfinite(aa) or min(ae,aa)<=0:raise ValueError("insufficient ATR history")
    long=str(trade["direction"]).lower() in ("long","bull","bullish");direction="Long" if long else "Short"
    rng=float(trade.get("rng",prev.high-prev.low));entry=float(trade["entry"]);origin=float(trade["origin"]);stop=float(trade["stop"])
    fib=float(trade["fib_1618"]);risk=abs(entry-stop)
    volavg=h1.volume.rolling(20).mean().iloc[i]
    vr=float(h1.volume.iloc[i]/volavg) if np.isfinite(volavg) and volavg else 1.
    h4=complete_h4(h1,act)
    if h4.empty:raise ValueError("no fully closed H4 bar")
    btcclosed=btc.loc[btc.index+pd.Timedelta(hours=4)<=act]
    htf=_sma_trend(h4,4,act,("Bullish","Bearish","Range"))
    bt=_sma_trend(btcclosed,4,act,("Up","Down","Range"))
    er=max(float(e.high-e.low),1e-10);body=abs(float(e.close-e.open))
    act_tick=tick_size or max(float(closed.close.iloc[-1])*1e-5,1e-6)
    eng_h1=h1.loc[h1.index+pd.Timedelta(hours=1)<=eng+pd.Timedelta(hours=1)]
    eng_h4=complete_h4(h1,eng+pd.Timedelta(hours=1))
    eng_tick1=max(float(eng_h1.close.iloc[-1])*1e-5,1e-6) if not eng_h1.empty else act_tick
    eng_tick4=max(float(eng_h4.close.iloc[-1])*1e-5,1e-6) if not eng_h4.empty else eng_tick1
    c=_confluence(h1,act,direction,act_tick)
    a1=_nearest(h1,eng+pd.Timedelta(hours=1),1,entry,long,eng_tick1);a4=_nearest(h4,eng+pd.Timedelta(hours=1),4,entry,long,eng_tick4)
    o1=_nearest(h1,eng+pd.Timedelta(hours=1),1,origin,long,eng_tick1);o4=_nearest(h4,eng+pd.Timedelta(hours=1),4,origin,long,eng_tick4)
    f={
    "direction":direction,"session":session_of(act.hour),"htf_trend":htf,"btc_trend":bt,"day":act.day_name()[:3],
    "bars_to_activation":int(trade.get("bars_to_activation",activation_bar_index-i)),
    "atr_pct_at_act":round(aa/float(ab.close),5),"atr_pct_at_eng":round(ae/float(e.close),5),
    "rng_pct":round(rng/entry*100,3),"stop_pct":round(risk/entry*100,3),
    "tp1618_pct":round(abs(fib-entry)/entry*100,3),"rng_to_atr":round(rng/ae,3),
    "vol_ratio":round(vr if np.isfinite(vr) else 1.,3),"hour":int(act.hour),"month":int(act.month),
    "htf_aligned":int((long and htf=="Bullish") or (not long and htf=="Bearish")),**c,
    "body_pct":round(body/er,3),"upper_wick_pct":round(float(e.high-max(e.open,e.close))/er,3),
    "lower_wick_pct":round(float(min(e.open,e.close)-e.low)/er,3),"engulf_ratio":round(er/rng,3) if rng else 1.,
    "entry_1h_at_level":a1[0],"entry_1h_dist_atr":a1[1],"entry_1h_is_origin":a1[2],"entry_1h_is_ft":a1[3],"entry_1h_is_broken":a1[4],"entry_1h_dir_match":a1[5],
    "entry_4h_at_level":a4[0],"entry_4h_dist_atr":a4[1],"entry_4h_is_origin":a4[2],"entry_4h_is_ft":a4[3],"entry_4h_is_broken":a4[4],"entry_4h_dir_match":a4[5],
    "origin_1h_dist_atr":o1[1],"origin_1h_is_origin":o1[2],"origin_1h_is_ft":o1[3],"origin_1h_is_broken":o1[4],"origin_1h_dir_match":o1[5],
    "origin_4h_dist_atr":o4[1],"origin_4h_is_origin":o4[2],"origin_4h_is_ft":o4[3],"origin_4h_is_broken":o4[4],"origin_4h_dir_match":o4[5]}
    if set(f)!=set(FEATURES) or not all(np.isfinite(float(f[k])) for k in NUM_FEATURES):raise ValueError("54-feature schema/nonfinite mismatch")
    return f

def build_feature_frame(trades,hourly,btc_4h):
    return pd.DataFrame([build_feature_row(r.to_dict(),hourly,btc_4h) for _,r in trades.iterrows()],index=trades.index,columns=FEATURES)
