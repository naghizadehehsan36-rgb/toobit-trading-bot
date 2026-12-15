#!/usr/bin/env python3
"""Public Toobit 5m data collector and isolated UniversalMACD comparison."""
import argparse, csv, json, time
from datetime import datetime, timezone
from pathlib import Path
import pandas as pd
import requests

BASE="https://api.toobit.com"; STEP=300000
DEFAULTS=["BTC","ETH","SOL","XRP","DOGE","LINK","ADA","LTC","AVAX","TRX","SUI","HBAR"]
COLS=["open_time_ms","open","high","low","close","volume","close_time_ms","quote_volume","trade_count","taker_buy_base_volume","taker_buy_quote_volume"]
S=requests.Session(); S.headers.update({"User-Agent":"toobit-universalmacd-research/1.0"})

def get(path, params=None):
    err=None
    for n in range(6):
        try:
            r=S.get(BASE+path,params=params,timeout=30)
            if r.status_code in (418,429,500,502,503,504): time.sleep(min(2**n,30)); continue
            r.raise_for_status(); data=r.json()
            if isinstance(data,dict) and data.get("code") not in (None,200,"200"): raise RuntimeError(data)
            return data
        except Exception as e:
            err=e
            if n==5: break
            time.sleep(min(2**n,30))
    raise RuntimeError(f"API request failed: {err}")

def symbols_for(wanted):
    info=get("/api/v1/exchangeInfo"); found={}
    for c in info.get("contracts",[]):
        u=str(c.get("underlying") or "").upper(); sym=str(c.get("symbol") or "")
        if u and c.get("status")=="TRADING" and sym.endswith("-SWAP-USDT"): found[u]=sym
    chosen=[found[x] for x in wanted if x in found]
    missing=[x for x in wanted if x not in found]
    if missing: print("Skipped unavailable contracts:",",".join(missing))
    if not chosen: raise RuntimeError("No requested active USDT-M perpetuals found")
    return chosen

def collect(symbol,start,end,directory):
    directory.mkdir(parents=True,exist_ok=True)
    file=directory/(symbol.replace("/","_")+"_5m.csv")
    # Toobit returns at most the latest 1,000 candles within endTime.
    # Walk backwards using the oldest open time in each page.
    cursor_end=end; bytime={}; calls=0
    while cursor_end>=start:
        data=get("/quote/v1/klines",{"symbol":symbol,"interval":"5m","startTime":start,"endTime":cursor_end,"limit":1000})
        calls+=1
        if isinstance(data,dict): data=data.get("data",[])
        if not isinstance(data,list) or not data: break
        batch=sorted(data,key=lambda x:int(x[0])); fresh=0
        for row in batch:
            t=int(row[0])
            if start<=t<=cursor_end and t not in bytime: bytime[t]=row[:11]; fresh+=1
        oldest=int(batch[0][0])
        next_end=oldest-1
        if next_end>=cursor_end or fresh==0:
            raise RuntimeError(f"Backward pagination stalled for {symbol}: end={cursor_end}, oldest={oldest}")
        cursor_end=next_end
        if len(batch)<1000: break
        if calls%100==0: print(symbol,len(bytime),"candles collected; oldest",datetime.fromtimestamp(oldest/1000,timezone.utc).isoformat())
        time.sleep(.12)
    rows=[bytime[t] for t in sorted(bytime)]
    with file.open("w",newline="",encoding="utf-8") as f:
        w=csv.writer(f); w.writerow(COLS); w.writerows(rows)
    if not rows: raise RuntimeError(f"No historical data for {symbol}")
    ts=sorted(bytime); gaps=sum(b-a!=STEP for a,b in zip(ts,ts[1:]))
    return {"symbol":symbol,"file":str(file),"bars":len(rows),
      "first_utc":datetime.fromtimestamp(ts[0]/1000,timezone.utc).isoformat(),
      "last_utc":datetime.fromtimestamp(ts[-1]/1000,timezone.utc).isoformat(),
      "gaps":gaps,"requests":calls}

def roi(age):
    return .213 if age<27 else .099 if age<60 else .03 if age<164 else 0.0

def talib_ema(series,period):
    # TA-Lib EMA seeds with the SMA of the first period, then applies alpha=2/(n+1).
    values=pd.to_numeric(series,errors="coerce").to_numpy(dtype=float)
    out=[float("nan")]*len(values)
    if len(values)<period: return pd.Series(out,index=series.index)
    seed=sum(values[:period])/period
    out[period-1]=seed; alpha=2.0/(period+1)
    prev=seed
    for i in range(period,len(values)):
        prev=(values[i]-prev)*alpha+prev
        out[i]=prev
    return pd.Series(out,index=series.index)

def signals(df,corrected):
    c=df.close.astype(float)
    e12=talib_ema(c,12)
    e26=talib_ema(c,26)
    u=e12/e26-1
    buy=u.between(-.01416,-.01176).fillna(False)
    # Upstream reversed sell bounds make Series.between return all False.
    sell=u.between(-.02323,-.00707).fillna(False) if corrected else u.between(-.00707,-.02323).fillna(False)
    return buy,sell

def backtest(df,corrected,fee,slip):
    df=df.sort_values("open_time_ms").drop_duplicates("open_time_ms").reset_index(drop=True).copy()
    for c in ("open","high","low","close"): df[c]=pd.to_numeric(df[c],errors="coerce")
    df=df.dropna(subset=["open","high","low","close"]).reset_index(drop=True)
    buy,sell=signals(df,corrected); cash=1.0; pos=None; trades=[]; peak=1.0; dd=0.0
    def close(px,ts,reason):
        nonlocal cash,pos
        fill=px*(1-slip); proceeds=pos["qty"]*fill*(1-fee); pnl=proceeds-pos["cost"]
        cash+=pnl
        trades.append({"entry_time_ms":pos["time"],"exit_time_ms":ts,"entry_price":pos["price"],
          "exit_price":fill,"net_return_pct":(proceeds/pos["cost"]-1)*100,
          "net_pnl_on_initial_equity":pnl,"reason":reason,
          "duration_minutes":(ts-pos["time"])/60000})
        pos=None
    for i in range(1,len(df)):
        r=df.iloc[i]; prev=i-1; ts=int(r.open_time_ms); op,hi,lo=map(float,(r.open,r.high,r.low))
        had_position = pos is not None
        if pos:
            age=(ts-pos["time"])/60000; stop=pos["price"]*(1-.318); target=pos["price"]*(1+roi(age))
            if op<=stop: close(op,ts,"stoploss_gap")
            elif op>=target: close(op,ts,"roi_gap")
            elif lo<=stop: close(stop,ts,"stoploss")
            elif hi>=target: close(target,ts,"roi")
            elif bool(sell.iloc[prev]): close(op,ts,"exit_signal")
        # Never close and reopen on the same candle; a fresh entry can occur next bar.
        if not had_position and pos is None and bool(buy.iloc[prev]):
            fill=op*(1+slip); qty=cash/(fill*(1+fee)); cost=qty*fill*(1+fee)
            pos={"time":ts,"price":fill,"qty":qty,"cost":cost}
        equity=cash+(pos["qty"]*float(r.close)*(1-fee)-pos["cost"] if pos else 0)
        peak=max(peak,equity); dd=max(dd,(peak-equity)/peak if peak else 0)
    if pos: close(float(df.iloc[-1].close),int(df.iloc[-1].open_time_ms),"end_of_data")
    wins=sum(t["net_pnl_on_initial_equity"]>0 for t in trades)
    gp=sum(t["net_pnl_on_initial_equity"] for t in trades if t["net_pnl_on_initial_equity"]>0)
    gl=-sum(t["net_pnl_on_initial_equity"] for t in trades if t["net_pnl_on_initial_equity"]<0)
    return {"trades":len(trades),"wins":wins,"losses":len(trades)-wins,
      "win_rate_pct":wins/len(trades)*100 if trades else 0,
      "profit_factor":gp/gl if gl else (None if gp==0 else "Infinity"),
      "net_return_pct":(cash-1)*100,"max_drawdown_pct":dd*100,"ending_equity":cash},trades

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--start",default="2022-02-22"); p.add_argument("--end")
    p.add_argument("--symbols",default=",".join(DEFAULTS))
    p.add_argument("--fee",type=float,default=.0006); p.add_argument("--slippage",type=float,default=.0005)
    p.add_argument("--data-dir",default="artifacts/universalmacd/data"); p.add_argument("--out-dir",default="artifacts/universalmacd")
    a=p.parse_args(); start=int(pd.Timestamp(a.start,tz="UTC").timestamp()*1000)
    end=int((pd.Timestamp(a.end,tz="UTC")+pd.Timedelta(days=1)).timestamp()*1000)-1 if a.end else (int(time.time()*1000)//STEP)*STEP-1
    out=Path(a.out_dir); data=Path(a.data_dir); out.mkdir(parents=True,exist_ok=True)
    # Six-month availability diagnostics across Toobit price feeds.
    probe_start=int((pd.Timestamp.now(tz="UTC")-pd.DateOffset(months=6)).timestamp()*1000)
    probe_end=end
    diagnostics=[]
    probes=[
      ("futures_last_price","/quote/v1/klines",{"symbol":"BTC-SWAP-USDT","interval":"5m","startTime":probe_start,"endTime":probe_end,"limit":1000}),
      ("spot_last_price","/quote/v1/klines",{"symbol":"BTCUSDT","interval":"5m","startTime":probe_start,"endTime":probe_end,"limit":1000}),
      ("futures_mark_price","/quote/v1/markPrice/klines",{"symbol":"BTC-SWAP-USDT","interval":"5m","from":probe_start,"to":probe_end,"limit":2000}),
      ("futures_index_price","/quote/v1/index/klines",{"symbol":"BTCUSDT","interval":"5m","from":probe_start,"to":probe_end,"limit":2000})
    ]
    for label,path,params in probes:
        try:
            result=get(path,params)
            rows=result.get("data",result.get("list",[])) if isinstance(result,dict) else result
            diagnostics.append({"feed":label,"first_page_rows":len(rows) if isinstance(rows,list) else 0,
              "first_open":(rows[0].get("time") if rows and isinstance(rows[0],dict) else (rows[0][0] if rows and isinstance(rows[0],list) else None)),
              "six_month_start_utc":datetime.fromtimestamp(probe_start/1000,timezone.utc).isoformat(),
              "requested_end_utc":datetime.fromtimestamp(probe_end/1000,timezone.utc).isoformat(),"error":None})
        except Exception as e:
            diagnostics.append({"feed":label,"first_page_rows":0,"error":str(e)})
    # Test whether historical endTime/from pagination works at several points in the six-month window.
    # Each probe asks for one UTC day; a non-empty response with timestamps inside that day
    # is evidence that the endpoint can serve historical windows (not merely the latest page).
    historical_days = ["2026-06-12", "2026-08-12", "2026-10-12", "2026-11-12"]
    historical_feeds = [
      ("futures_last_price", "/quote/v1/klines", {"symbol":"BTC-SWAP-USDT","interval":"5m","limit":1000}, "startTime", "endTime"),
      ("spot_last_price", "/quote/v1/klines", {"symbol":"BTCUSDT","interval":"5m","limit":1000}, "startTime", "endTime"),
      ("futures_mark_price", "/quote/v1/markPrice/klines", {"symbol":"BTC-SWAP-USDT","interval":"5m","limit":2000}, "from", "to"),
      ("futures_index_price", "/quote/v1/index/klines", {"symbol":"BTCUSDT","interval":"5m","limit":2000}, "from", "to")
    ]
    historical_probes=[]
    for day in historical_days:
      day_start=int(pd.Timestamp(day,tz="UTC").timestamp()*1000)
      day_end=day_start+24*60*60*1000-1
      for label,path,base_params,start_key,end_key in historical_feeds:
        params={**base_params,start_key:day_start,end_key:day_end}
        try:
          result=get(path,params)
          rows=result.get("data",result.get("list",[])) if isinstance(result,dict) else result
          stamps=[]
          if isinstance(rows,list):
            for row in rows:
              try: stamps.append(int(row.get("time") if isinstance(row,dict) else row[0]))
              except (TypeError,ValueError,IndexError): pass
          in_window=[t for t in stamps if day_start<=t<=day_end]
          historical_probes.append({"feed":label,"day":day,"rows":len(rows) if isinstance(rows,list) else 0,
            "in_window_rows":len(in_window),"first_utc":datetime.fromtimestamp(min(in_window)/1000,timezone.utc).isoformat() if in_window else None,
            "last_utc":datetime.fromtimestamp(max(in_window)/1000,timezone.utc).isoformat() if in_window else None,"error":None})
        except Exception as e:
          historical_probes.append({"feed":label,"day":day,"rows":0,"in_window_rows":0,"error":str(e)})
        time.sleep(.1)
    (out/"historical_window_probes.json").write_text(json.dumps(historical_probes,indent=2),encoding="utf-8")
    print("HISTORICAL_WINDOW_PROBES",json.dumps(historical_probes))
    (out/"six_month_feed_diagnostics.json").write_text(json.dumps(diagnostics,indent=2),encoding="utf-8")
    print("SIX_MONTH_FEED_DIAGNOSTICS",json.dumps(diagnostics))
    chosen=symbols_for([x.strip().upper() for x in a.symbols.split(",") if x.strip()])
    collection=[]; results=[]; logs=[]
    for sym in chosen:
        print("Collecting",sym,"from",a.start)
        probe_end=min(start+24*60*60*1000-1,end)
        probe=get("/quote/v1/klines",{"symbol":sym,"interval":"5m","startTime":start,"endTime":probe_end,"limit":1000})
        if isinstance(probe,dict): probe=probe.get("data",[])
        probe_count=len(probe) if isinstance(probe,list) else 0
        meta=collect(sym,start,end,data)
        meta["requested_start_probe_bars_24h"]=probe_count
        collection.append(meta); frame=pd.read_csv(meta["file"])
        for name,fix in (("upstream_defaults",False),("corrected_sell_range",True)):
            metrics,trades=backtest(frame,fix,a.fee,a.slippage); results.append({"symbol":sym,"variant":name,**metrics})
            for t in trades: t.update({"symbol":sym,"variant":name}); logs.append(t)
            print(sym,name,"trades",metrics["trades"],"PF",metrics["profit_factor"],"return",round(metrics["net_return_pct"],2))
    comparison=[]
    for name in ("upstream_defaults","corrected_sell_range"):
        subset=[t for t in logs if t["variant"]==name]
        gp=sum(t["net_pnl_on_initial_equity"] for t in subset if t["net_pnl_on_initial_equity"]>0)
        gl=-sum(t["net_pnl_on_initial_equity"] for t in subset if t["net_pnl_on_initial_equity"]<0)
        rs=[x for x in results if x["variant"]==name]
        comparison.append({"variant":name,"trades":len(subset),"wins":sum(t["net_pnl_on_initial_equity"]>0 for t in subset),
          "profit_factor":gp/gl if gl else (None if gp==0 else "Infinity"),
          "mean_symbol_return_pct":sum(x["net_return_pct"] for x in rs)/max(1,len(rs)),
          "fee_per_side":a.fee,"slippage_per_side":a.slippage,"funding_included":False,"leverage":1})
    complete=all(x["first_utc"]<=datetime.fromtimestamp((start+STEP)/1000,timezone.utc).isoformat() and
                 x["requested_start_probe_bars_24h"]>0 for x in collection)
    report={"strategy":"UniversalMACD","timeframe":"5m",
      "coverage_complete_for_requested_range":complete,
      "backtest_valid_for_full_period_decision":complete,
      "coverage_warning":None if complete else "Toobit public 5m endpoint did not provide the requested historical start window; reported metrics are exploratory only and must not be used to approve the strategy.",
      "source":"https://github.com/freqtrade/freqtrade-strategies/blob/main/user_data/strategies/UniversalMACD.py",
      "data_source":"Toobit public USDT-M /quote/v1/klines","start_utc":a.start,
      "end_utc":datetime.fromtimestamp(end/1000,timezone.utc).isoformat(),
      "assumptions":{"fee_per_side":a.fee,"slippage_per_side":a.slippage,"leverage":1,
       "funding_included":False,"same_candle_stop_and_roi":"stoploss-first","fills":"next candle open"},
      "collection":collection,"results_by_symbol":results,"comparison":comparison}
    (out/"report.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
    pd.DataFrame(logs).to_csv(out/"trades.csv",index=False)
    pd.DataFrame(results).to_csv(out/"results_by_symbol.csv",index=False)
    print(json.dumps({"comparison":comparison,"bars":{x["symbol"]:x["bars"] for x in collection}},indent=2))

if __name__=="__main__": main()
