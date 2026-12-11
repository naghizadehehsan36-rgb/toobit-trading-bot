#!/usr/bin/env python3
"""Faithful, research-only port of autoresearch-crypto HybridMM rules to Toobit ETH 5m."""
import json,time,urllib.parse,urllib.request
from pathlib import Path
import numpy as np,pandas as pd

BASE="https://api.toobit.com"
SYMBOL="ETH-SWAP-USDT"
INTERVAL="5m"
DAYS=60
FEE=0.0005
SLIP=0.00045
INITIAL=1000.0
NOTIONAL=0.25
OUT=Path("research/hybrid_mm_eth5m/data")
OUT.mkdir(parents=True,exist_ok=True)

def get(path,params):
    url=BASE+path+"?"+urllib.parse.urlencode(params)
    err=None
    for k in range(5):
        try:
            req=urllib.request.Request(url,headers={"Accept":"application/json","User-Agent":"toobit-hybridmm-research/1.0"})
            with urllib.request.urlopen(req,timeout=35) as r: data=json.loads(r.read().decode())
            if isinstance(data,dict) and data.get("code") not in (None,200):
                raise RuntimeError(str(data))
            return data
        except Exception as e:
            err=e
            if k<4: time.sleep(min(2**k,16))
    raise RuntimeError(str(err))

def fetch():
    rows=[];seen=set();cursor=int(time.time()*1000);pages=0
    earliest=cursor-DAYS*24*60*60*1000
    while cursor>earliest:
        batch=get("/quote/v1/klines",{"symbol":SYMBOL,"interval":INTERVAL,"startTime":earliest,"endTime":cursor,"limit":1000})
        if not isinstance(batch,list) or not batch: break
        fresh=[]
        for z in batch:
            if isinstance(z,list) and len(z)>=6:
                ts=int(z[0])
                if ts not in seen:seen.add(ts);fresh.append(z)
        if not fresh:break
        rows.extend(fresh);pages+=1
        oldest=min(int(z[0]) for z in fresh)
        if oldest>=cursor or len(batch)<1000:break
        cursor=oldest-1;time.sleep(.08)
    if not rows:raise RuntimeError("No Toobit candles returned")
    d=pd.DataFrame(rows)
    d["time"]=pd.to_datetime(pd.to_numeric(d[0]),unit="ms",utc=True)
    for n,i in [("open",1),("high",2),("low",3),("close",4),("volume",5)]:d[n]=pd.to_numeric(d[i],errors="coerce")
    d=d[["time","open","high","low","close","volume"]].dropna().drop_duplicates("time").sort_values("time").set_index("time")
    # Discard potentially incomplete latest candle.
    return d.iloc[:-1],pages

def indicators(d):
    x=d.copy();c=x.close
    delta=c.diff()
    gain=delta.clip(lower=0);loss=(-delta).clip(lower=0)
    ag=gain.ewm(alpha=1/14,adjust=False,min_periods=14).mean()
    al=loss.ewm(alpha=1/14,adjust=False,min_periods=14).mean()
    rs=ag/al.replace(0,np.nan)
    x["rsi"]=100-100/(1+rs)
    x["ema20"]=c.ewm(span=20,adjust=False).mean()
    x["ema40"]=c.ewm(span=40,adjust=False).mean()
    prev=c.shift()
    tr=pd.concat([x.high-x.low,(x.high-prev).abs(),(x.low-prev).abs()],axis=1).max(axis=1)
    x["atr"]=tr.ewm(alpha=1/14,adjust=False,min_periods=14).mean()
    return x.dropna()

def run(x):
    a=x.reset_index();trades=[];pos=None;pending=None
    for i in range(1,len(a)):
        r=a.iloc[i];p=a.iloc[i-1]
        if pos is None and pending is not None:
            side=pending
            entry=r.open*(1+SLIP if side==1 else 1-SLIP)
            pos={"side":side,"entry":entry,"entry_i":i,"entry_time":r.time,
                 "high":r.high,"low":r.low}
        reason=None;exit_px=None
        if pos is not None and i>pos["entry_i"]:
            side=pos["side"]
            pos["high"]=max(pos["high"],r.high)
            pos["low"]=min(pos["low"],r.low)
            if side==1:
                trail=pos["high"]-2.0*r.atr
                if r.close<trail:reason="ATR_TRAIL";exit_px=r.close
                elif r.ema20<r.ema40:reason="EMA_REVERSAL";exit_px=r.close
            else:
                trail=pos["low"]+2.0*r.atr
                if r.close>trail:reason="ATR_TRAIL";exit_px=r.close
                elif r.ema20>r.ema40:reason="EMA_REVERSAL";exit_px=r.close
            if reason is None and i-pos["entry_i"]>=24:
                reason="TIMEOUT";exit_px=r.close
            if reason:
                fill=exit_px*(1-SLIP if side==1 else 1+SLIP)
                gross=side*(fill-pos["entry"])/pos["entry"]
                net=gross-2*FEE
                trades.append({"symbol":"ETH","side":"LONG" if side==1 else "SHORT",
                  "entry_time":pos["entry_time"].isoformat(),"exit_time":r.time.isoformat(),
                  "entry":pos["entry"],"exit":fill,"exit_reason":reason,
                  "gross_return_pct":gross*100,"net_return_pct":net*100,
                  "net_return_fraction":net})
                pos=None
        # signal is generated at this bar close; execution only at next bar open
        pending=None
        if pos is None:
            long=(p.rsi<25 and r.rsi>=25 and r.close>r.ema20)
            short=(p.rsi>75 and r.rsi<=75 and r.close<r.ema20)
            if long:pending=1
            elif short:pending=-1
    if pos is not None:
        r=a.iloc[-1];side=pos["side"]
        fill=r.close*(1-SLIP if side==1 else 1+SLIP)
        gross=side*(fill-pos["entry"])/pos["entry"];net=gross-2*FEE
        trades.append({"symbol":"ETH","side":"LONG" if side==1 else "SHORT",
          "entry_time":pos["entry_time"].isoformat(),"exit_time":r.time.isoformat(),
          "entry":pos["entry"],"exit":fill,"exit_reason":"END_OF_DATA",
          "gross_return_pct":gross*100,"net_return_pct":net*100,"net_return_fraction":net})
    return trades

def metrics(ts):
    if not ts:return {"trades":0,"profit_factor":None,"win_rate_pct":None,"compounded_return_pct":None,"max_drawdown_pct":None}
    v=np.array([t["net_return_fraction"] for t in ts]);gp=v[v>0].sum();gl=-v[v<0].sum()
    eq=peak=INITIAL;dd=0.0
    for z in v:
        eq*=1+NOTIONAL*z;peak=max(peak,eq);dd=min(dd,eq/peak-1)
    return {"trades":len(v),"wins":int((v>0).sum()),"losses":int((v<0).sum()),
      "win_rate_pct":float((v>0).mean()*100),"profit_factor":float(gp/gl) if gl else None,
      "net_trade_return_pct":float(v.sum()*100),"compounded_return_pct":float((eq/INITIAL-1)*100),
      "ending_equity":float(eq),"max_drawdown_pct":float(dd*100)}

def main():
    d,pages=fetch();x=indicators(d);ts=run(x)
    ts.sort(key=lambda z:z["entry_time"])
    cutoff=x.index[int(.70*(len(x)-1))]
    ins=[t for t in ts if pd.Timestamp(t["entry_time"])<=cutoff]
    oos=[t for t in ts if pd.Timestamp(t["entry_time"])>cutoff]
    report={"strategy":"HybridMM / Q-RSI (source-code defaults, not README headline settings)",
      "source":"https://github.com/chencore/autoresearch-crypto/blob/dev-2.0/dex/strategies/hybrid_mm.py",
      "rules":{"timeframe":"5m","RSI":"Wilder RSI(14), long crosses up through 25; short crosses down through 75",
       "entry_filter":"long close > EMA20; short close < EMA20","exit":"2x ATR(14) trailing close, EMA20/EMA40 reversal, or 24-bar timeout",
       "execution":"signal on closed candle, entry next candle open, exits at close; one position at a time"},
      "data":{"symbol":SYMBOL,"bars":len(d),"pages":pages,"start":d.index[0].isoformat(),"end":d.index[-1].isoformat(),"warmup_bars_removed":len(d)-len(x)},
      "costs":{"taker_fee_each_side":FEE,"slippage_each_side":SLIP,"funding":"excluded"},
      "sizing":{"notional_fraction":NOTIONAL,"initial_equity":INITIAL},
      "split":{"chronological":"70/30 by candle timestamp","cutoff_utc":cutoff.isoformat()},
      "metrics_all":metrics(ts),"metrics_in_sample":metrics(ins),"metrics_out_of_sample":metrics(oos),
      "limitations":["Source README's claimed ~3.5 PF is not accompanied by a matching public report or exact commit/config; source-code defaults differ from README parameter summary.",
       "Only ETH tested because source claim is ETH 5m; period limited to last 60 days available in this test.",
       "Funding excluded; historical order-book fills and contract-specific execution constraints unavailable.",
       "Single-symbol OHLC approximation; not live evidence."]}
    (OUT/"report.json").write_text(json.dumps(report,indent=2))
    pd.DataFrame(ts).to_csv(OUT/"trades.csv",index=False)
    print(json.dumps(report,indent=2),flush=True)
if __name__=="__main__":main()
