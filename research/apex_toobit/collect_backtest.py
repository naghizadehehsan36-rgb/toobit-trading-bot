#!/usr/bin/env python3
"""Read-only replication of the published APEX no-pyramid breakout on Toobit 4h candles."""
from __future__ import annotations
import json, time, urllib.parse, urllib.request
from datetime import datetime, timezone
from pathlib import Path
import numpy as np
import pandas as pd

BASE="https://api.toobit.com"
OUT=Path("research/apex_toobit/data")
OUT.mkdir(parents=True,exist_ok=True)
ASSETS=["BTC","ETH","SOL","LINK","ADA","ARB","SUI","SEI"]
INITIAL=10.0
RISK_PCT=0.02
MAX_POSITIONS=3
FEE_SIDE=0.0005
SLIPPAGE_SIDE=0.00045
INTERVAL="4h"
BAR_MS=4*60*60*1000
LOOKBACK=1080
ATR_MULT=2.0
VOL_MULT=1.5

def get(path,params=None):
    url=BASE+path+("?"+urllib.parse.urlencode(params) if params else "")
    req=urllib.request.Request(url,headers={"Accept":"application/json","User-Agent":"toobit-apex-research/1.0"})
    for attempt in range(6):
        try:
            with urllib.request.urlopen(req,timeout=40) as r: obj=json.loads(r.read().decode())
            if isinstance(obj,dict) and obj.get("code") not in (None,200,"200"):
                raise RuntimeError(f"Toobit API {obj.get('code')}: {obj.get('msg')}")
            return obj
        except Exception:
            if attempt==5: raise
            time.sleep(min(2**attempt,20))

def unwrap_rows(obj):
    if isinstance(obj,list): return obj
    if isinstance(obj,dict):
        for k in ("data","result","list","rows"):
            if isinstance(obj.get(k),list): return obj[k]
    return []

def main():
    info=get("/api/v1/exchangeInfo")
    contracts=info.get("contracts",[]) if isinstance(info,dict) else []
    selected={}
    for base in ASSETS:
        matches=[]
        for c in contracts:
            sym=str(c.get("symbol",""))
            if c.get("status")!="TRADING" or c.get("inverse") is not False or c.get("quoteAsset")!="USDT": continue
            if c.get("baseAsset")==base or sym.startswith(base+"-"):
                if "SWAP" in sym: matches.append(c)
        if matches:
            c=sorted(matches,key=lambda x:x["symbol"])[0]
            selected[base]=c
    symbols=[selected[x]["symbol"] for x in ASSETS if x in selected]
    if len(symbols)<4: raise RuntimeError(f"Too few requested Toobit perpetuals found: {selected}")
    (OUT/"universe.json").write_text(json.dumps({"retrieved_utc":datetime.now(timezone.utc).isoformat(),
      "requested_bases":ASSETS,"selected_contracts":selected,"selected_count":len(symbols),
      "note":"Only currently active Toobit USDT-M perpetuals; delisted history unavailable."},indent=2))
    all_rows=[]; coverage=[]; failures=[]
    now=int(time.time()*1000)
    for n,symbol in enumerate(symbols,1):
        seen=set(); end=now; count=0; oldest=None; newest=None
        try:
            for page in range(100):
                obj=get("/quote/v1/klines",{"symbol":symbol,"interval":INTERVAL,"startTime":0,"endTime":end,"limit":1000})
                rows=unwrap_rows(obj)
                if not rows: break
                fresh=[]
                for k in rows:
                    if not isinstance(k,(list,tuple)) or len(k)<6: continue
                    ts=int(k[0])
                    if ts not in seen:
                        seen.add(ts); fresh.append(k)
                if not fresh: break
                fresh.sort(key=lambda z:int(z[0]))
                for k in fresh:
                    ts=int(k[0]); oldest=ts if oldest is None else min(oldest,ts); newest=ts if newest is None else max(newest,ts)
                    all_rows.append({"symbol":symbol,"base":next((a for a in ASSETS if selected.get(a,{}).get("symbol")==symbol),""),"time":ts,
                      "open":float(k[1]),"high":float(k[2]),"low":float(k[3]),"close":float(k[4]),"volume":float(k[5])})
                count+=len(fresh)
                next_end=min(int(k[0]) for k in fresh)-1
                if next_end>=end or len(rows)<1000: break
                end=next_end
                time.sleep(.10)
            coverage.append({"symbol":symbol,"bars_4h":count,
              "first_utc":datetime.fromtimestamp(oldest/1000,timezone.utc).isoformat() if oldest else None,
              "last_utc":datetime.fromtimestamp(newest/1000,timezone.utc).isoformat() if newest else None})
        except Exception as e: failures.append({"symbol":symbol,"error":str(e)})
        print(f"[{n}/{len(symbols)}] {symbol}: {count} 4h bars",flush=True)
        time.sleep(.12)
    bars=pd.DataFrame(all_rows)
    if bars.empty: raise RuntimeError("Toobit returned no 4h candles")
    bars=bars.drop_duplicates(["symbol","time"]).sort_values(["symbol","time"])
    bars.to_csv(OUT/"toobit_4h_ohlcv.csv",index=False)
    (OUT/"coverage.json").write_text(json.dumps({"coverage":coverage,"failures":failures},indent=2))
    backtest(bars,coverage,failures,selected)

def indicators(df):
    d=df.copy()
    d["sma50"]=d.close.rolling(50).mean()
    d["sma200"]=d.close.rolling(200).mean()
    prev=d.close.shift(1)
    tr=pd.concat([d.high-d.low,(d.high-prev).abs(),(d.low-prev).abs()],axis=1).max(axis=1)
    d["atr14"]=tr.ewm(alpha=1/14,adjust=False).mean()
    d["vol_sma20"]=d.volume.rolling(20).mean()
    d["prior_180d_high"]=d.high.rolling(LOOKBACK).max().shift(1)
    d["prior_20bar_low"]=d.low.rolling(20).min().shift(1)
    return d

def backtest(bars,coverage,failures,selected):
    data={}
    for sym,g in bars.groupby("symbol"):
        d=g.copy()
        d["dt"]=pd.to_datetime(d.time,unit="ms",utc=True)
        d=d.set_index("dt").sort_index()
        data[sym]=indicators(d)
    timeline=sorted(set().union(*[set(d.index) for d in data.values()]))
    positions={}
    pending={}
    cash=INITIAL
    trades=[]
    eqrows=[]
    fee=FEE_SIDE+SLIPPAGE_SIDE
    def mark_equity(ts):
        unreal=0.0
        for sym,p in positions.items():
            d=data[sym]
            if ts in d.index:
                px=float(d.loc[ts,"close"])
                unreal+=(px-p["entry"])*p["remaining_size"]
        return cash+unreal
    for ts in timeline:
        # Execute signals generated on the prior completed bar at this bar's open.
        if ts in pending:
            for sym,signal in pending.pop(ts):
                if sym in positions or len(positions)>=MAX_POSITIONS: continue
                d=data[sym]
                if ts not in d.index: continue
                row=d.loc[ts]
                entry=float(row.open)
                atr=float(signal["atr"])
                stop=entry-ATR_MULT*atr
                if not np.isfinite(stop) or stop<=0 or stop>=entry: continue
                equity=max(mark_equity(ts),0)
                risk_cash=equity*RISK_PCT
                size=risk_cash/(entry-stop)
                # Bound gross notional to current equity; no leverage assumed.
                size=min(size,max(equity,0)/entry) if entry>0 else 0
                if size<=0: continue
                entry_cost=entry*size*fee
                cash-=entry_cost
                positions[sym]={"entry_time":ts,"entry":entry,"initial_size":size,"remaining_size":size,
                  "stop":stop,"target":entry+2*(entry-stop),"scaled":False,"entry_cost":entry_cost,
                  "realized_before_exit":-entry_cost,"risk_cash":risk_cash}
        # Manage positions conservatively. If stop and target both touch in one candle, stop wins.
        for sym in list(positions):
            d=data[sym]
            if ts not in d.index: continue
            row=d.loc[ts]; p=positions[sym]
            hi,lo=float(row.high),float(row.low)
            if lo<=p["stop"]:
                px=p["stop"]
                size=p["remaining_size"]
                exit_cost=px*size*fee
                realized=(px-p["entry"])*size-exit_cost
                cash+=(px-p["entry"])*size-exit_cost
                total=p["realized_before_exit"]+realized
                trades.append({"symbol":sym,"entry_time":p["entry_time"].isoformat(),"exit_time":ts.isoformat(),
                  "entry":p["entry"],"exit":px,"net_pnl":total,"R":total/p["risk_cash"] if p["risk_cash"] else None,
                  "reason":"trail_or_stop","bars_held":int((ts-p["entry_time"])/pd.Timedelta(hours=4))})
                del positions[sym]; continue
            if not p["scaled"] and hi>=p["target"]:
                part=p["initial_size"]*.5
                px=p["target"]; cost=px*part*fee
                pnl=(px-p["entry"])*part-cost
                cash+=pnl; p["realized_before_exit"]+=pnl
                p["remaining_size"]=p["initial_size"]*.5
                p["stop"]=p["entry"]; p["scaled"]=True
            if p["scaled"]:
                idx=d.index.get_loc(ts)
                prior_low=d["low"].iloc[max(0,idx-20):idx].min()
                if np.isfinite(prior_low) and prior_low>p["stop"]: p["stop"]=float(prior_low)
        # Generate next-open entries from completed close. Deterministic asset ordering.
        candidates=[]
        for sym,d in data.items():
            if sym in positions or ts not in d.index: continue
            idx=d.index.get_loc(ts)
            if idx<max(LOOKBACK,200) or idx+1>=len(d): continue
            r=d.iloc[idx]
            vals=[r.close,r.sma50,r.sma200,r.atr14,r.vol_sma20,r.prior_180d_high]
            if not all(np.isfinite(float(x)) for x in vals): continue
            if not (r.close>r.sma50>r.sma200): continue
            if not (r.close>r.prior_180d_high): continue
            if not (r.volume>r.vol_sma20*VOL_MULT): continue
            nxt=d.index[idx+1]
            candidates.append((sym,nxt,{"atr":float(r.atr14)}))
        slots=MAX_POSITIONS-len(positions)-sum(len(v) for v in pending.values())
        for sym,nxt,sig in candidates[:max(0,slots)]:
            pending.setdefault(nxt,[]).append((sym,sig))
        eqrows.append({"time":ts.isoformat(),"equity":mark_equity(ts),"cash":cash,"open_positions":len(positions)})
    # Mark open positions at final close and charge exit cost; report them as closed at sample end.
    if timeline:
        end=timeline[-1]
        for sym,p in list(positions.items()):
            d=data[sym]; px=float(d.loc[:end,"close"].iloc[-1]); size=p["remaining_size"]
            cost=px*size*fee; pnl=(px-p["entry"])*size-cost; cash+=pnl
            total=p["realized_before_exit"]+pnl
            trades.append({"symbol":sym,"entry_time":p["entry_time"].isoformat(),"exit_time":end.isoformat(),
              "entry":p["entry"],"exit":px,"net_pnl":total,"R":total/p["risk_cash"] if p["risk_cash"] else None,
              "reason":"end_of_sample","bars_held":int((end-p["entry_time"])/pd.Timedelta(hours=4))})
        positions.clear()
        if eqrows: eqrows[-1]["equity"]=cash
    eq=pd.DataFrame(eqrows)
    if eq.empty: raise RuntimeError("No equity observations")
    eq["time"]=pd.to_datetime(eq.time,utc=True); eq=eq.set_index("time")
    tr=pd.DataFrame(trades)
    eq["peak"]=eq.equity.cummax()
    dd=eq.equity/eq.peak-1
    daily=eq.equity.resample("1D").last().dropna().pct_change().dropna()
    def metrics(sub_eq,sub_tr):
        if sub_eq.empty: return {}
        x=sub_eq.equity
        days=max((x.index[-1]-x.index[0]).total_seconds()/86400,1)
        ret=(x.iloc[-1]/x.iloc[0]-1)*100 if x.iloc[0]>0 else None
        daily_r=x.resample("1D").last().dropna().pct_change().dropna()
        winners=sub_tr[sub_tr.net_pnl>0] if not sub_tr.empty else pd.DataFrame()
        losers=sub_tr[sub_tr.net_pnl<0] if not sub_tr.empty else pd.DataFrame()
        return {"start":x.index[0].isoformat(),"end":x.index[-1].isoformat(),"bars":len(x),
          "trades":len(sub_tr),"total_return_pct":ret,
          "cagr_pct":((x.iloc[-1]/x.iloc[0])**(365/days)-1)*100 if x.iloc[-1]>0 and x.iloc[0]>0 else None,
          "max_drawdown_pct":float((x/x.cummax()-1).min()*100),
          "daily_sharpe_sqrt365":float(daily_r.mean()/daily_r.std()*np.sqrt(365)) if len(daily_r)>1 and daily_r.std()>0 else None,
          "trade_profit_factor":float(winners.net_pnl.sum()/-losers.net_pnl.sum()) if len(losers) and -losers.net_pnl.sum()>0 else None,
          "win_rate_pct":float((sub_tr.net_pnl>0).mean()*100) if len(sub_tr) else None,
          "net_pnl":float(sub_tr.net_pnl.sum()) if len(sub_tr) else 0.0}
    # Fixed chronological split: first 70% / final 30% of full portfolio bar timeline.
    split=int(len(eq)*.70)
    p1eq=eq.iloc[:split]; p2eq=eq.iloc[split:]
    p1tr=tr[pd.to_datetime(tr.exit_time,utc=True)<=p1eq.index[-1]] if len(tr) else tr
    p2tr=tr[pd.to_datetime(tr.exit_time,utc=True)>p1eq.index[-1]] if len(tr) else tr
    report={"strategy":"APEX_NO_PYRAMID_TOOBIT_4H",
      "source_strategy":"Apex — Multi-Asset 6-Month-High Breakout (No Pyramid), EstebanSP23/crypto_systematic_research",
      "rules":{"universe":ASSETS,"entry":"close > previous 1080-bar high, close > SMA50 > SMA200, volume > 1.5x SMA20; execute next 4h open",
        "initial_stop":"entry - 2*ATR14","scale_out":"50% at +2R; move stop to breakeven","trailing_stop":"remaining half trails prior 20-bar low",
        "risk_per_trade_pct":2,"max_concurrent_positions":3,"pyramiding":False,
        "execution_cost_per_side":{"taker_fee":FEE_SIDE,"slippage":SLIPPAGE_SIDE},
        "gross_exposure_cap":"1.0x equity; no leverage assumed"},
      "data":{"interval":"4h","bars_total":int(len(bars)),"symbols_with_data":int(bars.symbol.nunique()),
        "first_utc":pd.to_datetime(bars.time.min(),unit="ms",utc=True).isoformat(),
        "last_utc":pd.to_datetime(bars.time.max(),unit="ms",utc=True).isoformat(),
        "coverage":coverage,"failed_symbols":failures,
        "survivorship_bias":"Only currently active contracts selected; delisted contracts unavailable.",
        "funding":"Excluded. Historical funding coverage not certified in this run."},
      "full_sample":metrics(eq,tr),"in_sample_first_70pct":metrics(p1eq,p1tr),
      "out_of_sample_last_30pct":metrics(p2eq,p2tr),
      "limitations":["This is a research replication, not an exchange-fill-accurate simulation.",
        "Current active universe causes survivorship bias.","Funding excluded; long-duration perpetual positions may incur material funding.",
        "A $10 account may fail exchange minimum order quantity/notional filters; those filters are not yet simulated.",
        "Intrabar ordering is conservative: stop is checked before target when both occur in one candle.",
        "The original source reported Binance/BloFin results; these are not transferable guarantees."]}
    (OUT/"apex_toobit_backtest.json").write_text(json.dumps(report,indent=2))
    tr.to_csv(OUT/"trades.csv",index=False)
    eq.to_csv(OUT/"equity_curve.csv")
    print(json.dumps({k:v for k,v in report.items() if k not in ("data","limitations")},indent=2),flush=True)
    print(json.dumps(report["data"],indent=2),flush=True)

if __name__=="__main__": main()
