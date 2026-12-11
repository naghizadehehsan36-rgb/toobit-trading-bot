#!/usr/bin/env python3
"""Read-only Toobit replication of QUANTLAB's T13/T34 mean-reversion candidate.

Important: Toobit currently exposes only a short history for these eight symbols.
This run therefore uses a chronological 70/30 exploratory split, NOT the source
paper's 2024/25/26 walk-forward validation. It is not a promotion/live signal.
"""
from __future__ import annotations
import json, time, urllib.parse, urllib.request
from datetime import datetime, timezone
from pathlib import Path
import numpy as np
import pandas as pd
from sklearn.preprocessing import StandardScaler
from sklearn.svm import SVC

BASE = "https://api.toobit.com"
ASSETS = ["ADA", "BNB", "BTC", "DOGE", "ETH", "LINK", "LTC", "XRP"]
FAM_A = ["BBW_STRICT", "RV_LO", "DST_NR", "PRG_VH"]
BASE_FEATS = ["atr_rank", "adx14", "rsi14", "ema_dist_pct", "prev_body_r",
              "prev_range_r", "rel_vol", "bb_width", "real_vol_20", "hour", "dow"]
SPECIAL = ["breadth_q", "dist_hi48", "green_streak"]
FEATS = BASE_FEATS + SPECIAL
IS_LOOKBACK, RECAL_EVERY = 500, 168
FEE_PER_SIDE, SLIP_PER_SIDE = 0.0005, 0.00045
RR, RISK_PCT, Q = 1.5, 0.01, 0.65
OUT = Path("research/regime_mr_toobit/data")
OUT.mkdir(parents=True, exist_ok=True)
HEADERS = {"Accept":"application/json","User-Agent":"toobit-regime-mr-research/1.0"}

def get(path, params=None, retries=5):
    url=BASE+path
    if params: url += "?"+urllib.parse.urlencode(params)
    err=None
    for attempt in range(retries):
        try:
            req=urllib.request.Request(url,headers=HEADERS)
            with urllib.request.urlopen(req,timeout=30) as resp: data=json.loads(resp.read().decode())
            if isinstance(data,dict) and data.get("code") not in (None,200):
                raise RuntimeError(f"API {data.get('code')}: {data.get('msg')}")
            return data
        except Exception as e:
            err=e
            if attempt+1<retries: time.sleep(min(2**attempt,20))
    raise RuntimeError(str(err))

def fetch_symbol(symbol):
    rows=[]; seen=set(); end_cursor=int(time.time()*1000); pages=0
    for _ in range(250):
        data=get("/quote/v1/klines",{"symbol":symbol,"interval":"1h","startTime":0,"endTime":end_cursor,"limit":1000})
        if not isinstance(data,list) or not data: break
        fresh=[]
        for k in data:
            if isinstance(k,list) and len(k)>=6 and int(k[0]) not in seen:
                seen.add(int(k[0])); fresh.append(k)
        if not fresh: break
        rows.extend(fresh); pages+=1
        oldest=min(int(k[0]) for k in fresh); nxt=oldest-1
        if nxt>=end_cursor or len(data)<1000: break
        end_cursor=nxt; time.sleep(.10)
    if not rows: return pd.DataFrame(),pages
    d=pd.DataFrame(rows)
    d["time"]=pd.to_datetime(pd.to_numeric(d[0]),unit="ms",utc=True)
    for col,ix in [("open",1),("high",2),("low",3),("close",4),("volume",5)]:
        d[col]=pd.to_numeric(d[ix],errors="coerce")
    d=d[["time","open","high","low","close","volume"]].dropna().drop_duplicates("time").sort_values("time").set_index("time")
    return d,pages

def ema(s,n): return s.ewm(span=n,adjust=False).mean()
def atr(df,n=14):
    pc=df.close.shift(1)
    tr=pd.concat([df.high-df.low,(df.high-pc).abs(),(df.low-pc).abs()],axis=1).max(axis=1)
    return tr.ewm(alpha=1/n,adjust=False).mean()
def adx(df,n=14):
    pc=df.close.shift(1)
    tr=pd.concat([df.high-df.low,(df.high-pc).abs(),(df.low-pc).abs()],axis=1).max(axis=1)
    up=df.high-df.high.shift(1); down=df.low.shift(1)-df.low
    plus=pd.Series(np.where((up>down)&(up>0),up,0.0),index=df.index)
    minus=pd.Series(np.where((down>up)&(down>0),down,0.0),index=df.index)
    sm=tr.ewm(alpha=1/n,adjust=False).mean()
    p=100*plus.ewm(alpha=1/n,adjust=False).mean()/sm.replace(0,np.nan)
    m=100*minus.ewm(alpha=1/n,adjust=False).mean()/sm.replace(0,np.nan)
    den=(p+m).replace(0,np.nan)
    return (100*(p-m).abs()/den).ewm(alpha=1/n,adjust=False).mean().fillna(0.0)
def features(df):
    f=df.copy(); c,h,l,o=f.close,f.high,f.low,f.open
    f["ema200"]=ema(c,200); f["ema50"]=ema(c,50); f["ema20"]=ema(c,20)
    f["atr14"]=atr(f); f["adx14"]=adx(f)
    mid=c.rolling(20).mean(); std=c.rolling(20).std(ddof=0)
    f["bb_width"]=2*std/mid.replace(0,np.nan)*100
    f["real_vol_20"]=c.pct_change().rolling(20).std()*100
    f["ema_dist_pct"]=(c/f.ema200-1)*100
    f["prev_range_r"]=(h.shift(1)-l.shift(1)).abs()/c.shift(1)*100
    f["prev_body_r"]=(c.shift(1)-o.shift(1)).abs()/c.shift(1)*100
    f["rsi14"]=(100-100/(1+(c.diff().clip(lower=0).rolling(14).mean()/(-c.diff().clip(upper=0)).rolling(14).mean().replace(0,np.nan))))
    f["rel_vol"]=f.volume/f.volume.rolling(20).mean().replace(0,np.nan)
    f["atr_pct"]=f.atr14/c.replace(0,np.nan)*100
    f["atr_rank"]=f.atr_pct.rolling(100).rank(pct=True)*100
    return f.dropna(subset=["ema200","atr14","adx14","ema_dist_pct","real_vol_20","bb_width","prev_range_r","prev_body_r","rsi14","rel_vol","atr_rank"])

COND={"DST_NR":("ema_dist_pct","lt",.33),"BBW_STRICT":("bb_width","lt",.25),
      "RV_LO":("real_vol_20","lt",.33),"PRG_VH":("prev_range_r","gt",.80)}
def signal_mask(f):
    n=len(f); sig=np.zeros(n,dtype=bool); cal=IS_LOOKBACK
    while cal<n:
        end=min(cal+RECAL_EVERY,n); hist=f.iloc[cal-IS_LOOKBACK:cal]
        ok=np.ones(end-cal,dtype=bool)
        for key,(col,mode,q) in COND.items():
            th=hist[col].quantile(q); v=f[col].values[cal:end]
            ok &= (v<th) if mode=="lt" else (v>th)
        sig[cal:end]=ok; cal=end
    c,o,rv=f.close.values,f.open.values,f.rel_vol.values
    gate=(c>o)&(c>np.roll(c,1))&(rv>1.5); gate[0]=False
    return sig&gate&np.isfinite(c)&np.isfinite(o)&np.isfinite(rv)

def simulate(f,sig,sym):
    c,h,l=f.close.values,f.high.values,f.low.values; av=f.atr14.values
    trades=[]; pos=None
    for i in range(IS_LOOKBACK+1,len(f)):
        if pos is not None:
            e,a,sl,tp,ei=pos; done=None
            if h[i]>=tp: done=(RR,"TP")
            elif l[i]<=sl: done=(-1.0,"SL")
            if done:
                r,why=done
                trades.append({"sym":sym,"entry_time":f.index[ei],"exit_time":f.index[i],
                               "r":r,"exit_type":why,"bars_in":i-ei,"entry":e,"atr":a})
                pos=None
        if pos is not None or not sig[i]: continue
        a=av[i]
        if not np.isfinite(a) or a<=0: continue
        e=c[i]; pos=(e,a,e-a,e+RR*a,i)
    return trades

def build_rows(raw,frames,breadth_pct):
    out=[]
    for t in raw:
        f=frames[t["sym"]]; ts=t["entry_time"]
        if ts not in f.index: continue
        row=f.loc[ts]; i=f.index.get_loc(ts); hi=f.close.rolling(48).max().iloc[i]
        dist=(row.close/hi-1)*100 if pd.notna(hi) and hi>0 else 0.
        streak=0
        for k in range(6):
            j=i-k
            if j<0 or f.close.iloc[j]<=f.open.iloc[j]: break
            streak+=1
        bq=float(breadth_pct.reindex(pd.DatetimeIndex([ts]),method="ffill").iloc[0]) if ts>=breadth_pct.index[0] else 50.
        out.append({"sym":t["sym"],"ts":ts,"r":t["r"],"win":int(t["r"]>0),
                    **{c:row.get(c,0) for c in BASE_FEATS},
                    "breadth_q":bq,"dist_hi48":dist,"green_streak":streak,
                    "exit_time":t["exit_time"]})
    return pd.DataFrame(out).sort_values("ts").reset_index(drop=True)

def stats(trades,label):
    if not trades: return {"label":label,"n":0}
    x=sorted(trades,key=lambda z:z["entry_time"])
    rs=np.array([t["r"]-2*(FEE_PER_SIDE+SLIP_PER_SIDE)*t["entry"]/t["atr"] for t in x])
    wins=rs[rs>0]; losses=rs[rs<0]; pf=float(wins.sum()/abs(losses.sum())) if len(losses) else None
    eq=peak=100.; mdd=0.
    monthly={}
    for t,r in zip(x,rs):
        eq*=max(0.,1+RISK_PCT*r); peak=max(peak,eq); mdd=min(mdd,eq/peak-1)
        key=t["entry_time"].strftime("%Y-%m"); monthly[key]=monthly.get(key,0.)+r
    return {"label":label,"n":len(x),"win_rate":float((rs>0).mean()),"profit_factor":pf,
            "net_R":float(rs.sum()),"mean_R":float(rs.mean()),"ending_equity_100_risk1pct":eq,
            "return_pct":float((eq/100-1)*100),"max_drawdown_pct":float(mdd*100),
            "profitable_months":int(sum(v>0 for v in monthly.values())),"months":int(len(monthly)),
            "fee_per_side":FEE_PER_SIDE,"slippage_per_side":SLIP_PER_SIDE}

def main():
    info=get("/api/v1/exchangeInfo"); contracts=info.get("contracts",[]) if isinstance(info,dict) else []
    eligible={c.get("symbol") for c in contracts if c.get("status")=="TRADING" and c.get("inverse") is False and c.get("quoteAsset")=="USDT"}
    frames={}; coverage=[]; raw=[]
    for a in ASSETS:
        s=f"{a}-SWAP-USDT"
        if s not in eligible:
            coverage.append({"asset":a,"symbol":s,"status":"NO_ACTIVE_LINEAR_CONTRACT"}); continue
        df,pages=fetch_symbol(s)
        if df.empty:
            coverage.append({"asset":a,"symbol":s,"status":"NO_BARS","pages":pages}); continue
        f=features(df)
        if len(f)<IS_LOOKBACK+RECAL_EVERY+100:
            coverage.append({"asset":a,"symbol":s,"status":"INSUFFICIENT_BARS","bars":len(f)}); continue
        frames[a]=f
        tr=simulate(f,signal_mask(f),a); raw.extend(tr)
        coverage.append({"asset":a,"symbol":s,"bars":len(df),"feature_bars":len(f),"pages":pages,
                         "first_utc":f.index[0].isoformat(),"last_utc":f.index[-1].isoformat(),
                         "raw_closed_trades":len([t for t in tr if t["exit_type"]!="OPEN"])})
        print(f"{a}: bars={len(df)} closed_trades={len(tr)}",flush=True)
        time.sleep(.1)
    raw=[t for t in raw if t["exit_type"]!="OPEN"]
    if len(frames)<3 or len(raw)<60:
        dates=[t["entry_time"] for t in raw]
        result={"verdict":"DATA_OR_SAMPLE_INSUFFICIENT_FOR_SVM",
                "reason":"The full SVM candidate is not testable with fewer than 60 completed source-family trades. Raw Family-A trades are reported as diagnostics only.",
                "coverage":coverage,"raw_trade_count":len(raw),
                "data_period_start":min(x["first_utc"] for x in coverage if x.get("first_utc")),
                "data_period_end":max(x["last_utc"] for x in coverage if x.get("last_utc")),
                "raw_family_a_diagnostic":stats(raw,"raw_FAM_A_all_available")}
        if raw: pd.DataFrame(raw).to_csv(OUT/"raw_trades.csv",index=False)
        (OUT/"backtest_report.json").write_text(json.dumps(result,indent=2)); print(json.dumps(result,indent=2)); return
    above=pd.DataFrame({s:(f.close>f.ema20).astype(float) for s,f in frames.items()}).sort_index()
    breadth=above.mean(axis=1,skipna=True); breadth_pct=breadth.rolling(100,min_periods=50).rank(pct=True)*100
    mldf=build_rows(raw,frames,breadth_pct)
    cut=mldf.ts.quantile(.70)
    # Purge labels whose trades resolve on/after the test boundary.
    train=mldf[(mldf.ts<cut)&(mldf.exit_time<cut)].copy()
    test=mldf[(mldf.ts>=cut)].copy()
    adaptive=lambda d: (d.atr_rank<=70)|(d.ema_dist_pct.abs()<=2.0)
    train=train[adaptive(train)]; test=test[adaptive(test)]
    if len(train)<50 or len(test)<20:
        result={"verdict":"DATA_OR_SAMPLE_INSUFFICIENT","reason":"After causal purge and adaptive VolCeil, train/test sample is too small.",
                "coverage":coverage,"raw_trade_count":len(raw),"train_candidates":len(train),"test_candidates":len(test),
                "split_utc":cut.isoformat()}
        (OUT/"backtest_report.json").write_text(json.dumps(result,indent=2)); print(json.dumps(result,indent=2)); return
    scaler=StandardScaler(); X=scaler.fit_transform(train[FEATS].fillna(0).values)
    clf=SVC(C=1.0,gamma="scale",probability=True,random_state=0); clf.fit(X,train.win.values)
    p_train=clf.predict_proba(X)[:,1]; threshold=float(np.quantile(p_train,1-Q))
    test=test.copy(); test["prob_win"]=clf.predict_proba(scaler.transform(test[FEATS].fillna(0).values))[:,1]
    kept_ts=set(test.loc[test.prob_win>=threshold,"ts"])
    # Timestamp collision can occur across assets. Filter by (symbol, entry timestamp).
    kept={(r.sym,r.ts) for r in test.itertuples() if r.prob_win>=threshold}
    raw_test=[t for t in raw if t["entry_time"]>=cut]
    filtered=[t for t in raw_test if (t["sym"],t["entry_time"]) in kept]
    raw_test=[t for t in raw_test if any((t["sym"],t["entry_time"])==(r["sym"],r["entry_time"]) for r in raw)]
    result={"strategy":"QUANTLAB T13/T34 FAM_A + SVM q0.65 + adaptive VolCeil",
            "verdict":"EXPLORATORY_ONLY_NOT_PROMOTABLE",
            "data_period_start":min(x["first_utc"] for x in coverage if x.get("first_utc")),
            "data_period_end":max(x["last_utc"] for x in coverage if x.get("last_utc")),
            "split_utc":cut.isoformat(),"assets_loaded":list(frames),"coverage":coverage,
            "candidate_counts":{"raw_closed_total":len(raw),"train_after_purge_and_volceil":len(train),
                                "test_after_volceil":len(test),"test_kept_by_svm":len(filtered)},
            "decision_threshold_from_train_only":threshold,
            "raw_test":stats(raw_test,"raw_FAM_A_test"),
            "svm_adaptive_test":stats(filtered,"SVM_q65_adaptive_test"),
            "limitations":["Only recent Toobit listing history is available; no 2023-2025 walk-forward replication.",
                           "Eight source assets only; current contracts introduce survivorship bias.",
                           "70/30 split is exploratory, not the source's year-by-year blind validation.",
                           "Fees 0.05%/side and slippage 0.045%/side are modeled; actual fills/funding are unavailable.",
                           "OHLC TP-before-SL ordering is optimistic when both levels trade in one candle.",
                           "No live orders, account endpoints, or strategy registry changes are used."]}
    (OUT/"backtest_report.json").write_text(json.dumps(result,indent=2))
    pd.DataFrame(raw).to_csv(OUT/"raw_trades.csv",index=False)
    test.to_csv(OUT/"test_predictions.csv",index=False)
    print(json.dumps(result,indent=2),flush=True)

if __name__=="__main__": main()
