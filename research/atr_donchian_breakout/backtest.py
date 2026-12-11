#!/usr/bin/env python3
"""Research-only Toobit 1h trend breakout. No exchange trading or account access."""
import json, time, urllib.parse, urllib.request
from pathlib import Path
import numpy as np, pandas as pd

BASE="https://api.toobit.com"
SYMBOLS=["BTC","ETH","SOL","BNB","XRP","ADA","DOGE","LINK","LTC","AVAX","BCH","TRX","DOT","ETC","APT","ATOM","NEAR","FIL","ARB","OP"]
FEE=0.0005
SLIP=0.00045
START_EQUITY=1000.0
NOTIONAL_FRACTION=0.25
OUT=Path("research/atr_donchian_breakout/data")
OUT.mkdir(parents=True,exist_ok=True)
HEADERS={"Accept":"application/json","User-Agent":"toobit-atr-donchian-research/1.0"}

def get(path,params=None):
    url=BASE+path
    if params: url+="?"+urllib.parse.urlencode(params)
    err=None
    for k in range(5):
        try:
            req=urllib.request.Request(url,headers=HEADERS)
            with urllib.request.urlopen(req,timeout=35) as r: data=json.loads(r.read().decode())
            if isinstance(data,dict) and data.get("code") not in (None,200):
                raise RuntimeError(f"API {data.get('code')}: {data.get('msg')}")
            return data
        except Exception as e:
            err=e
            if k<4: time.sleep(min(2**k,16))
    raise RuntimeError(str(err))

def fetch(symbol):
    rows=[]; seen=set(); cursor=int(time.time()*1000); pages=0
    for _ in range(500):
        batch=get("/quote/v1/klines",{"symbol":symbol,"interval":"1h","startTime":0,"endTime":cursor,"limit":1000})
        if not isinstance(batch,list) or not batch: break
        fresh=[]
        for z in batch:
            if isinstance(z,list) and len(z)>=6:
                ts=int(z[0])
                if ts not in seen: seen.add(ts); fresh.append(z)
        if not fresh: break
        rows.extend(fresh); pages+=1
        oldest=min(int(z[0]) for z in fresh)
        if oldest>=cursor or len(batch)<1000: break
        cursor=oldest-1; time.sleep(.06)
    if not rows: return pd.DataFrame(),pages
    d=pd.DataFrame(rows)
    d["time"]=pd.to_datetime(pd.to_numeric(d[0]),unit="ms",utc=True)
    for n,i in [("open",1),("high",2),("low",3),("close",4),("volume",5)]: d[n]=pd.to_numeric(d[i],errors="coerce")
    d=d[["time","open","high","low","close","volume"]].dropna().drop_duplicates("time").sort_values("time").set_index("time")
    return d.iloc[:-1],pages

def calc(d):
    x=d.copy(); c=x.close; p=c.shift()
    tr=pd.concat([x.high-x.low,(x.high-p).abs(),(x.low-p).abs()],axis=1).max(axis=1)
    x["atr"]=tr.ewm(alpha=1/20,adjust=False).mean()
    x["ema200"]=c.ewm(span=200,adjust=False).mean()
    up=x.high.diff(); dn=-x.low.diff()
    plus=pd.Series(np.where((up>dn)&(up>0),up,0.),index=x.index)
    minus=pd.Series(np.where((dn>up)&(dn>0),dn,0.),index=x.index)
    sm=tr.ewm(alpha=1/14,adjust=False).mean().replace(0,np.nan)
    pdi=100*plus.ewm(alpha=1/14,adjust=False).mean()/sm
    mdi=100*minus.ewm(alpha=1/14,adjust=False).mean()/sm
    x["adx"]=(100*(pdi-mdi).abs()/(pdi+mdi).replace(0,np.nan)).ewm(alpha=1/14,adjust=False).mean()
    x["upper"]=x.high.rolling(40).max().shift(1)
    x["lower"]=x.low.rolling(40).min().shift(1)
    x["atr_pct"]=x.atr/x.close
    return x.dropna()

def run_symbol(x,sym):
    a=x.reset_index(); out=[]; pos=None; pending=None
    for i in range(1,len(a)):
        r=a.iloc[i]; prev=a.iloc[i-1]
        # Existing positions are managed using this candle's OHLC.
        if pos:
            side=pos["side"]; stop=pos["stop"]; target=pos["target"]
            sh=(r.low<=stop) if side==1 else (r.high>=stop)
            th=(r.high>=target) if side==1 else (r.low<=target)
            reason=None; px=None
            if sh: reason="STOP_OR_TRAIL"; px=stop
            elif th: reason="TARGET"; px=target
            else:
                fav=(r.close-pos["entry"])*side/pos["risk"]
                if fav>=2:
                    candidate=r.close-2.5*r.atr if side==1 else r.close+2.5*r.atr
                    pos["stop"]=max(pos["stop"],candidate) if side==1 else min(pos["stop"],candidate)
                if i-pos["entry_i"]>=240: reason="TIME"; px=r.close
            if reason:
                fill=px*(1-SLIP if side==1 else 1+SLIP)
                gross=side*(fill-pos["entry"])/pos["entry"]
                net=gross-2*FEE
                out.append({"symbol":sym,"side":"LONG" if side==1 else "SHORT","entry_time":pos["time"].isoformat(),
                            "exit_time":r.time.isoformat(),"entry":pos["entry"],"exit":fill,"exit_reason":reason,
                            "gross_return_pct":gross*100,"net_return_pct":net*100,"net_return_fraction":net})
                pos=None
        # Signal is known only after previous candle closes; enter at current candle open.
        if pos is None and pending is not None:
            side=pending
            entry=r.open*(1+SLIP if side==1 else 1-SLIP)
            risk=2.0*prev.atr
            stop=entry-side*risk
            target=entry+side*5.0*risk
            pos={"side":side,"entry":entry,"stop":stop,"target":target,"risk":risk,"entry_i":i,"time":r.time}
        # Build a new signal from the fully closed current candle for next candle entry.
        long=(r.close>r.ema200 and r.ema200>prev.ema200 and r.adx>=22 and r.close>r.upper)
        short=(r.close<r.ema200 and r.ema200<prev.ema200 and r.adx>=22 and r.close<r.lower)
        pending=1 if long else (-1 if short else None)
    if pos:
        r=a.iloc[-1]; fill=r.close*(1-SLIP if pos["side"]==1 else 1+SLIP)
        gross=pos["side"]*(fill-pos["entry"])/pos["entry"]; net=gross-2*FEE
        out.append({"symbol":sym,"side":"LONG" if pos["side"]==1 else "SHORT","entry_time":pos["time"].isoformat(),
                    "exit_time":r.time.isoformat(),"entry":pos["entry"],"exit":fill,"exit_reason":"END_OF_DATA",
                    "gross_return_pct":gross*100,"net_return_pct":net*100,"net_return_fraction":net})
    return out

def metrics(trades):
    if not trades:return {"trades":0,"profit_factor":None}
    v=np.array([t["net_return_fraction"] for t in trades]); gp=v[v>0].sum(); gl=-v[v<0].sum()
    eq=peak=START_EQUITY; dd=0
    for z in v:
        eq*=1+NOTIONAL_FRACTION*z; peak=max(peak,eq); dd=min(dd,eq/peak-1)
    return {"trades":len(v),"wins":int((v>0).sum()),"losses":int((v<0).sum()),
      "win_rate_pct":float((v>0).mean()*100),"profit_factor":float(gp/gl) if gl else None,
      "net_trade_return_pct":float(v.sum()*100),"compounded_return_pct":float((eq/START_EQUITY-1)*100),
      "ending_equity":float(eq),"max_drawdown_pct":float(dd*100)}

def main():
    info=get("/api/v1/exchangeInfo"); contracts=info.get("contracts",[]) if isinstance(info,dict) else []
    eligible={z.get("symbol") for z in contracts if z.get("status")=="TRADING" and z.get("inverse") is False and z.get("quoteAsset")=="USDT"}
    alltr=[]; coverage=[]
    for base in SYMBOLS:
        sym=base+"-SWAP-USDT"
        if sym not in eligible: coverage.append({"symbol":sym,"status":"NOT_ACTIVE"}); continue
        d,pages=fetch(sym)
        if len(d)<1500: coverage.append({"symbol":sym,"status":"INSUFFICIENT_DATA","bars":len(d)}); continue
        x=calc(d); trades=run_symbol(x,base); alltr.extend(trades)
        coverage.append({"symbol":sym,"status":"OK","bars":len(d),"pages":pages,"start":d.index[0].isoformat(),"end":d.index[-1].isoformat(),"trades":len(trades)})
        print(f"{base}: bars={len(d)} trades={len(trades)}",flush=True)
    alltr.sort(key=lambda t:t["entry_time"])
    if alltr:
        cutoff=pd.Timestamp(sorted(t["entry_time"] for t in alltr)[int(.70*(len(alltr)-1))])
        is_tr=[t for t in alltr if pd.Timestamp(t["entry_time"])<=cutoff]
        oos_tr=[t for t in alltr if pd.Timestamp(t["entry_time"])>cutoff]
    else: cutoff=None; is_tr=[]; oos_tr=[]
    report={"strategy":"ATR Donchian Trend Breakout v1","rules":{
      "timeframe":"1h","entry":"40-bar Donchian breakout; close/EMA200 direction and EMA200 slope agree; ADX>=22",
      "initial_stop":"2x ATR(20)","target":"5R fixed target","trail":"after 2R favorable close, 2.5x ATR trailing stop",
      "max_holding_bars":240,"entry_fill":"next candle open","intrabar":"stop-first if stop and target both touched"},
      "period_start":min((z["start"] for z in coverage if z.get("start")),default=None),
      "period_end":max((z["end"] for z in coverage if z.get("end")),default=None),
      "symbols_tested":sum(z["status"]=="OK" for z in coverage),"coverage":coverage,
      "costs":{"taker_fee_each_side":FEE,"slippage_each_side":SLIP,"funding":"excluded"},
      "sizing":{"fixed_notional_fraction":NOTIONAL_FRACTION,"initial_equity":START_EQUITY},
      "split":{"method":"chronological 70/30 by trade entry timestamp","cutoff_utc":str(cutoff) if cutoff is not None else None},
      "metrics_all":metrics(alltr),"metrics_in_sample":metrics(is_tr),"metrics_out_of_sample":metrics(oos_tr),
      "limitations":["Funding excluded; this can materially change perpetual-futures results.",
       "Current active contract universe creates survivorship/listing-history bias.",
       "OHLC fills approximate; no historical order book, mark price, liquidation or contract-step simulation.",
       "Trades across symbols are serialized for equity compounding; concurrent portfolio exposure is not modeled.",
       "This is a research-only test and does not alter or place live orders."]}
    (OUT/"report.json").write_text(json.dumps(report,indent=2))
    pd.DataFrame(alltr).to_csv(OUT/"trades.csv",index=False)
    (OUT/"coverage.json").write_text(json.dumps(coverage,indent=2))
    print(json.dumps(report,indent=2),flush=True)
if __name__=="__main__": main()
