#!/usr/bin/env python3
"""Read-only Toobit replication of Multi-Timeframe Trend Retest (15m/4h).

Implements the public source's entry/exit rules, but uses conservative stop-first
intrabar ordering, 0.05% taker fee + 0.045% slippage per side, and 0.5% equity
initial risk (5% equity * 10x notional as in source sizing). No live endpoints.
"""
import json, time, urllib.parse, urllib.request
from pathlib import Path
import numpy as np
import pandas as pd

BASE="https://api.toobit.com"
SYMBOLS=["BTC","ETH","SOL","BNB","XRP","ADA","DOGE","LINK","LTC","AVAX","BCH","TRX","DOT","ETC","APT","ATOM","NEAR","FIL","ARB","OP"]
FEE=0.0005
SLIP=0.00045
START_EQUITY=1000.0
RISK_NOTIONAL_FRACTION=0.50
MAX_HOLD=100
RETEST_WINDOW=20
OUT=Path("research/mtf_trend_retest_toobit/data")
OUT.mkdir(parents=True,exist_ok=True)
HEADERS={"Accept":"application/json","User-Agent":"toobit-mtf-trend-retest-research/1.0"}

def get(path,params=None):
    url=BASE+path
    if params: url+="?"+urllib.parse.urlencode(params)
    err=None
    for k in range(5):
        try:
            req=urllib.request.Request(url,headers=HEADERS)
            with urllib.request.urlopen(req,timeout=30) as r: data=json.loads(r.read().decode())
            if isinstance(data,dict) and data.get("code") not in (None,200):
                raise RuntimeError(f"API {data.get('code')}: {data.get('msg')}")
            return data
        except Exception as e:
            err=e
            if k<4: time.sleep(min(2**k,16))
    raise RuntimeError(str(err))

def fetch(sym):
    rows=[]; seen=set(); cursor=int(time.time()*1000); pages=0
    for _ in range(500):
        batch=get("/quote/v1/klines",{"symbol":sym,"interval":"15m","startTime":0,"endTime":cursor,"limit":1000})
        if not isinstance(batch,list) or not batch: break
        fresh=[]
        for x in batch:
            if isinstance(x,list) and len(x)>=6:
                ts=int(x[0])
                if ts not in seen: seen.add(ts); fresh.append(x)
        if not fresh: break
        rows.extend(fresh); pages+=1
        oldest=min(int(x[0]) for x in fresh)
        if oldest>=cursor or len(batch)<1000: break
        cursor=oldest-1
        time.sleep(.08)
    if not rows: return pd.DataFrame(),pages
    d=pd.DataFrame(rows)
    d["time"]=pd.to_datetime(pd.to_numeric(d[0]),unit="ms",utc=True)
    for name,i in [("open",1),("high",2),("low",3),("close",4),("volume",5)]:
        d[name]=pd.to_numeric(d[i],errors="coerce")
    d=d[["time","open","high","low","close","volume"]].dropna().drop_duplicates("time").sort_values("time").set_index("time")
    # Never trade on the currently forming candle.
    if len(d): d=d.iloc[:-1]
    return d,pages

def ema(s,n): return s.ewm(span=n,adjust=False).mean()
def wilder(s,n): return s.ewm(alpha=1/n,adjust=False).mean()
def indicators(d):
    x=d.copy(); c=x.close; prev=c.shift(1)
    tr=pd.concat([x.high-x.low,(x.high-prev).abs(),(x.low-prev).abs()],axis=1).max(axis=1)
    x["atr"]=wilder(tr,14)
    up=x.high.diff(); dn=-x.low.diff()
    plus=pd.Series(np.where((up>dn)&(up>0),up,0.0),index=x.index)
    minus=pd.Series(np.where((dn>up)&(dn>0),dn,0.0),index=x.index)
    sm=wilder(tr,14).replace(0,np.nan)
    pdi=100*wilder(plus,14)/sm; mdi=100*wilder(minus,14)/sm
    x["adx"]=wilder(100*(pdi-mdi).abs()/(pdi+mdi).replace(0,np.nan),14)
    x["ema9"]=ema(c,9); x["ema15"]=ema(c,15)
    x["vol50"]=x.volume.rolling(50,min_periods=50).mean()
    # 4h bars are labelled by opening time; shift indicators one complete bar.
    h4=d.resample("4h",label="left",closed="left").agg({"open":"first","high":"max","low":"min","close":"last","volume":"sum"}).dropna()
    h4["ema100"]=ema(h4.close,100); h4["ema200"]=ema(h4.close,200)
    h4["ema100_prev"]=h4.ema100.shift(1)
    completed=h4[["ema100","ema200","ema100_prev"]].shift(1)
    x=x.join(completed.reindex(x.index,method="ffill"))
    return x.dropna(subset=["atr","adx","ema9","ema15","vol50","ema100","ema200","ema100_prev"])

def backtest(x,sym):
    c=x.close.to_numpy(); hi=x.high.to_numpy(); lo=x.low.to_numpy()
    e9=x.ema9.to_numpy(); e15=x.ema15.to_numpy(); adxv=x.adx.to_numpy()
    vol=x.volume.to_numpy(); vma=x.vol50.to_numpy(); atr=x.atr.to_numpy()
    m100=x.ema100.to_numpy(); m200=x.ema200.to_numpy(); mprev=x.ema100_prev.to_numpy()
    idx=x.index; trades=[]; pending=None; pos=None; last_cross=-10**9
    for i in range(1,len(x)):
        # manage open trade first; conservative stop-first if both touched.
        if pos:
            direction=pos["dir"]; stop=pos["stop"]; target=pos["target"]
            stop_hit=(lo[i]<=stop) if direction==1 else (hi[i]>=stop)
            target_hit=(hi[i]>=target) if direction==1 else (lo[i]<=target)
            if stop_hit:
                px=stop*(1-SLIP if direction==1 else 1+SLIP)
                pos["gross"] += pos["remaining"]*direction*(px-pos["entry"])/pos["entry"]
                pos["reason"]="TRAIL_OR_SL"; pos["exit_time"]=idx[i]
                trades.append(pos); pos=None
            elif target_hit and not pos["partial"]:
                pos["gross"] += .5*direction*(target-pos["entry"])/pos["entry"]
                pos["partial"]=True; pos["remaining"]=.5
                pos["stop"]=max(pos["stop"],pos["entry"]) if direction==1 else min(pos["stop"],pos["entry"])
            if pos:
                if pos["partial"]:
                    trail=2*atr[i]
                    pos["stop"]=max(pos["stop"],c[i]-trail) if direction==1 else min(pos["stop"],c[i]+trail)
                if i-pos["entry_i"]>=MAX_HOLD:
                    px=c[i]*(1-SLIP if direction==1 else 1+SLIP)
                    pos["gross"]+=pos["remaining"]*direction*(px-pos["entry"])/pos["entry"]
                    pos["reason"]="TIME"; pos["exit_time"]=idx[i]; trades.append(pos); pos=None
        # signal logic at candle close
        bull=m100[i]>m200[i] and c[i]>m100[i] and c[i]>m200[i] and m100[i]>mprev[i]
        bear=m100[i]<m200[i] and c[i]<m100[i] and c[i]<m200[i] and m100[i]<mprev[i]
        cross_up=e9[i]>e15[i] and e9[i-1]<=e15[i-1]
        cross_dn=e9[i]<e15[i] and e9[i-1]>=e15[i-1]
        if cross_up and bull:
            pending={"dir":1,"bar":i,"vol_ok":vol[i]>2*vma[i]}
        elif cross_dn and bear:
            pending={"dir":-1,"bar":i,"vol_ok":vol[i]>2*vma[i]}
        elif cross_up or cross_dn:
            pending=None
        if pos is None and pending:
            if i-pending["bar"]>RETEST_WINDOW: pending=None
            elif pending["vol_ok"] and adxv[i]>=20:
                direction=pending["dir"]
                retest=(lo[i]<=e9[i] and c[i]>e15[i]) if direction==1 else (hi[i]>=e9[i] and c[i]<e15[i])
                dist=abs(c[i]-e9[i])/e9[i]
                if retest and dist<=.01:
                    entry=c[i]*(1+SLIP if direction==1 else 1-SLIP)
                    stop=entry*(1-.01 if direction==1 else 1+.01)
                    pos={"sym":sym,"dir":direction,"entry_time":idx[i],"entry_i":i,"entry":entry,
                         "stop":stop,"target":entry*(1+direction*.015),"partial":False,
                         "remaining":1.0,"gross":0.0,"reason":"","exit_time":None}
                    pending=None
    if pos:
        px=c[-1]*(1-SLIP if pos["dir"]==1 else 1+SLIP)
        pos["gross"]+=pos["remaining"]*pos["dir"]*(px-pos["entry"])/pos["entry"]
        pos["reason"]="END_OF_DATA"; pos["exit_time"]=idx[-1]; trades.append(pos)
    for t in trades:
        # charge fees on entry and actual total exit notional (including partial).
        t["net_return_fraction"]=t["gross"]-2*FEE*(1.0 if t["partial"] else 1.0)
        t["net_R"]=t["net_return_fraction"]/.01
        t["entry_time"]=t["entry_time"].isoformat(); t["exit_time"]=t["exit_time"].isoformat()
    return trades

def summarize(trades):
    if not trades: return {"trades":0,"profit_factor":None}
    r=np.array([t["net_return_fraction"] for t in trades],float)
    win=r[r>0].sum(); loss=abs(r[r<0].sum())
    eq=peak=START_EQUITY; dd=0
    for v in r:
        eq*=1+RISK_NOTIONAL_FRACTION*v
        peak=max(peak,eq); dd=min(dd,eq/peak-1)
    months={}
    for t,v in zip(trades,r):
        m=t["entry_time"][:7]; months[m]=months.get(m,0)+v
    return {"trades":len(r),"wins":int((r>0).sum()),"losses":int((r<0).sum()),
            "win_rate_pct":float((r>0).mean()*100),"profit_factor":float(win/loss) if loss else None,
            "net_trade_return_pct":float(r.sum()*100),"compounded_return_pct":float((eq/START_EQUITY-1)*100),
            "ending_equity":float(eq),"max_drawdown_pct":float(dd*100),
            "profitable_months":int(sum(v>0 for v in months.values())),"months":len(months)}

def main():
    info=get("/api/v1/exchangeInfo")
    contracts=info.get("contracts",[]) if isinstance(info,dict) else []
    eligible={c.get("symbol") for c in contracts if c.get("status")=="TRADING" and c.get("inverse") is False and c.get("quoteAsset")=="USDT"}
    alltr=[]; coverage=[]
    for base in SYMBOLS:
        symbol=f"{base}-SWAP-USDT"
        if symbol not in eligible:
            coverage.append({"symbol":symbol,"status":"NOT_ACTIVE_LINEAR_USDT"}); continue
        d,pages=fetch(symbol)
        if d.empty:
            coverage.append({"symbol":symbol,"status":"NO_DATA"}); continue
        x=indicators(d)
        if len(x)<1500:
            coverage.append({"symbol":symbol,"status":"INSUFFICIENT_BARS","bars":len(d),"usable":len(x)}); continue
        tr=backtest(x,base); alltr.extend(tr)
        coverage.append({"symbol":symbol,"status":"OK","bars":len(d),"usable_bars":len(x),"pages":pages,
                         "start_utc":x.index[0].isoformat(),"end_utc":x.index[-1].isoformat(),"trades":len(tr)})
        print(f"{base}: {len(d)} bars, {len(tr)} trades",flush=True); time.sleep(.1)
    alltr.sort(key=lambda z:z["entry_time"])
    report={"strategy":"Multi-Timeframe Trend Retest (4h EMA100/200 + 15m EMA9/15, ADX, 2x volume, retest)",
            "source":"PravarP11/multi-timeframe-trend-retest-strategy",
            "verdict":"EXPLORATORY_TOOBIT_REPLICATION",
            "period_start":min([x["start_utc"] for x in coverage if x.get("start_utc")],default=None),
            "period_end":max([x["end_utc"] for x in coverage if x.get("end_utc")],default=None),
            "symbols_tested":len([x for x in coverage if x["status"]=="OK"]),
            "coverage":coverage,"costs":{"taker_fee_per_side":FEE,"slippage_per_side":SLIP},
            "sizing":{"source_notional":RISK_NOTIONAL_FRACTION,"initial_stop_pct":1.0,
                      "approx_initial_equity_risk_pct":RISK_NOTIONAL_FRACTION},
            "metrics":summarize(alltr),
            "limitations":["Toobit listing history may be shorter than the source's 2.5-year OOS window.",
                           "Historical order-book fills and funding are unavailable; funding excluded.",
                           "Conservative stop-first ordering when stop and target touch in the same candle.",
                           "Portfolio metric compounds closed-trade returns in chronological order; simultaneous exposure is not modeled.",
                           "The source code's sizing uses 5% equity times 10x leverage; this test mirrors 50% notional, not exchange leverage.",
                           "This is a research-only backtest, not a live-trading recommendation."]}
    (OUT/"report.json").write_text(json.dumps(report,indent=2))
    pd.DataFrame(alltr).to_csv(OUT/"trades.csv",index=False)
    (OUT/"coverage.json").write_text(json.dumps(coverage,indent=2))
    print(json.dumps(report,indent=2),flush=True)

if __name__=="__main__": main()
