#!/usr/bin/env python3
"""Transparent reconstruction of the unpublished RSI-divergence + Hawkes + MTF model.

This is NOT the author's original code. All reconstruction assumptions are
centralized in CONFIG and written into the output report.
"""
import argparse, json
from pathlib import Path
import numpy as np
import pandas as pd

CONFIG={
 "rsi_period":14,"atr_period":14,"pivot_left":3,"pivot_right":3,
 "hawkes_quantile_window":180,"hawkes_event_quantile":0.90,
 "hawkes_mu":0.05,"hawkes_alpha":0.35,"hawkes_beta":0.15,
 "hawkes_gate_quantile":0.40,"daily_ema_fast":50,"daily_ema_slow":200,
 "daily_rsi_long_min":50,"daily_rsi_short_max":50,
 "initial_stop_atr":2.0,"trailing_stop_atr":3.0,"max_hold_4h_bars":60,
 "fee_per_side":0.0015,"slippage_per_side":0.0005,"leverage":1.0,
 "execution":"signal on closed 4h bar; entry at next bar open; adverse slippage both sides",
 "exit_priority":"intrabar stop before indicator/time exit; gap-through stop fills at open"
}

def rsi(s,n):
 d=s.diff(); up=d.clip(lower=0); dn=-d.clip(upper=0)
 au=up.ewm(alpha=1/n,adjust=False,min_periods=n).mean()
 ad=dn.ewm(alpha=1/n,adjust=False,min_periods=n).mean()
 rs=au/ad.replace(0,np.nan)
 return 100-100/(1+rs)

def atr(df,n):
 pc=df.close.shift()
 tr=pd.concat([df.high-df.low,(df.high-pc).abs(),(df.low-pc).abs()],axis=1).max(axis=1)
 return tr.ewm(alpha=1/n,adjust=False,min_periods=n).mean()

def load(path,interval):
 d=pd.read_csv(path); d["time"]=pd.to_datetime(d.open_time_ms,unit="ms",utc=True)
 d=d.sort_values("time").drop_duplicates("time").set_index("time")
 for c in ["open","high","low","close","volume"]: d[c]=pd.to_numeric(d[c],errors="coerce")
 return d.dropna(subset=["open","high","low","close"])

def build_daily(d):
 x=d.copy(); x["rsi_d"]=rsi(x.close,CONFIG["rsi_period"])
 x["ema_fast"]=x.close.ewm(span=CONFIG["daily_ema_fast"],adjust=False).mean()
 x["ema_slow"]=x.close.ewm(span=CONFIG["daily_ema_slow"],adjust=False).mean()
 x["available_at"]=x.index+pd.Timedelta(days=1)
 return x[["available_at","rsi_d","ema_fast","ema_slow"]].reset_index(drop=True)

def build_hawkes(x):
 ret=np.log(x.close).diff().abs()
 threshold=ret.shift(1).rolling(CONFIG["hawkes_quantile_window"],min_periods=60).quantile(CONFIG["hawkes_event_quantile"])
 events=(ret>threshold).fillna(False).astype(float)
 lam=np.zeros(len(x)); mu=CONFIG["hawkes_mu"]
 decay=np.exp(-CONFIG["hawkes_beta"])
 for i in range(1,len(x)):
  lam[i]=mu+(lam[i-1]-mu)*decay+CONFIG["hawkes_alpha"]*events.iloc[i-1]
 gate=pd.Series(lam,index=x.index)
 cutoff=gate.shift(1).rolling(CONFIG["hawkes_quantile_window"],min_periods=60).quantile(CONFIG["hawkes_gate_quantile"])
 return gate,cutoff

def run(four,daily):
 x=four.copy(); x["rsi"]=rsi(x.close,CONFIG["rsi_period"]); x["atr"]=atr(x,CONFIG["atr_period"])
 x["hawkes"],x["hawkes_cut"]=build_hawkes(x)
 # Daily values become usable only after the daily candle has closed.
 d=build_daily(daily)
 x=x.reset_index().rename(columns={x.index.name or "index":"bar_time"})
 x["bar_close_time"]=x.bar_time+pd.Timedelta(hours=4)
 x=pd.merge_asof(x.sort_values("bar_close_time"),d.sort_values("available_at"),
                 left_on="bar_close_time",right_on="available_at",direction="backward")
 n=len(x); trades=[]; position=None
 lows=[]; highs=[]
 for i in range(CONFIG["pivot_left"]+CONFIG["pivot_right"],n-1):
  center=i-CONFIG["pivot_right"]
  lo=center-CONFIG["pivot_left"]; hi=center+CONFIG["pivot_right"]
  if lo>=0 and x.low.iloc[center]==x.low.iloc[lo:hi+1].min():
   lows.append((center,float(x.low.iloc[center]),float(x.rsi.iloc[center])))
  if lo>=0 and x.high.iloc[center]==x.high.iloc[lo:hi+1].max():
   highs.append((center,float(x.high.iloc[center]),float(x.rsi.iloc[center])))
  # One active BTC position; update/exit using this completed bar.
  row=x.iloc[i]; o,h,l,c=float(row.open),float(row.high),float(row.low),float(row.close)
  if position:
   side=position["side"]; stop=position["stop"]; atrv=float(row.atr) if pd.notna(row.atr) else position["atr"]
   if side=="long":
    # Test the stop carried into this bar before updating the trailing stop.
    hit=l<=stop
    stop_px=o if o<stop else stop
    if not hit:
     position["best"]=max(position["best"],h)
     position["stop"]=max(stop,position["best"]-CONFIG["trailing_stop_atr"]*atrv)
   else:
    hit=h>=stop
    stop_px=o if o>stop else stop
    if not hit:
     position["best"]=min(position["best"],l)
     position["stop"]=min(stop,position["best"]+CONFIG["trailing_stop_atr"]*atrv)
   opposite=(side=="long" and len(highs)>=2 and highs[-1][1]>highs[-2][1] and highs[-1][2]<highs[-2][2]) or (side=="short" and len(lows)>=2 and lows[-1][1]<lows[-2][1] and lows[-1][2]>lows[-2][2])
   trend_flip=(side=="long" and pd.notna(row.ema_fast) and row.ema_fast<row.ema_slow) or (side=="short" and pd.notna(row.ema_fast) and row.ema_fast>row.ema_slow)
   timed=i-position["entry_i"]>=CONFIG["max_hold_4h_bars"]
   if hit or opposite or trend_flip or timed:
    raw_exit=stop_px if hit else c
    exit_px=raw_exit*(1-CONFIG["slippage_per_side"] if side=="long" else 1+CONFIG["slippage_per_side"])
    entry=position["entry"]
    gross=(exit_px/entry-1) if side=="long" else (entry/exit_px-1)
    net=gross-CONFIG["fee_per_side"]*2
    trades.append({"side":side,"entry_time":position["entry_time"],"exit_time":row.bar_close_time.isoformat(),
      "entry_price":entry,"exit_price":exit_px,"gross_return":gross,"net_return":net,
      "exit_reason":"stop" if hit else ("opposite_divergence" if opposite else ("trend_flip" if trend_flip else "time"))})
    position=None
  if position is None and pd.notna(row.atr) and pd.notna(row.hawkes_cut) and row.hawkes>=row.hawkes_cut and pd.notna(row.rsi_d) and pd.notna(row.ema_fast) and pd.notna(row.ema_slow):
   bull=len(lows)>=2 and lows[-1][0]==i-CONFIG["pivot_right"] and lows[-1][1]<lows[-2][1] and lows[-1][2]>lows[-2][2]
   bear=len(highs)>=2 and highs[-1][0]==i-CONFIG["pivot_right"] and highs[-1][1]>highs[-2][1] and highs[-1][2]<highs[-2][2]
   long_ok=row.close>row.ema_slow and row.ema_fast>row.ema_slow and row.rsi_d>=CONFIG["daily_rsi_long_min"]
   short_ok=row.close<row.ema_slow and row.ema_fast<row.ema_slow and row.rsi_d<=CONFIG["daily_rsi_short_max"]
   side="long" if bull and long_ok else ("short" if bear and short_ok else None)
   if side:
    nxt=x.iloc[i+1]; raw=float(nxt.open)
    entry=raw*(1+CONFIG["slippage_per_side"] if side=="long" else 1-CONFIG["slippage_per_side"])
    a=float(row.atr); initial=entry-CONFIG["initial_stop_atr"]*a if side=="long" else entry+CONFIG["initial_stop_atr"]*a
    position={"side":side,"entry":entry,"entry_time":nxt.bar_time.isoformat(),"entry_i":i+1,
      "atr":a,"stop":initial,"best":float(nxt.open)}
 # Force close a remaining position at final close and disclose it separately.
 open_trade=None
 if position:
  last=x.iloc[-1]; px=float(last.close)*(1-CONFIG["slippage_per_side"] if position["side"]=="long" else 1+CONFIG["slippage_per_side"])
  gross=(px/position["entry"]-1) if position["side"]=="long" else (position["entry"]/px-1)
  open_trade={"side":position["side"],"entry_time":position["entry_time"],"exit_time":last.bar_close_time.isoformat(),
    "net_return":gross-CONFIG["fee_per_side"]*2,"status":"forced_end_mark_not_closed"}
 # Metrics on closed trades only.
 vals=np.array([t["net_return"] for t in trades],dtype=float)
 wins=vals[vals>0]; losses=vals[vals<0]
 pf=float(wins.sum()/abs(losses.sum())) if len(losses) else (None if len(wins) else 0.0)
 eq=np.cumprod(1+vals) if len(vals) else np.array([1.0])
 peak=np.maximum.accumulate(eq); dd=float(np.min(eq/peak-1)) if len(eq) else 0.0
 report={"strategy":"RSI Divergence + Hawkes + MTF (independent reconstruction)",
  "source_code_status":"original author code and CSVs not found; this is a disclosed approximation",
  "symbol":"BTC-SWAP-USDT","bars_4h":len(four),"bars_1d":len(daily),
  "start_utc":four.index.min().isoformat(),"end_utc":four.index.max().isoformat(),
  "closed_trades":len(trades),"wins":int((vals>0).sum()),"losses":int((vals<0).sum()),
  "win_rate":float((vals>0).mean()) if len(vals) else 0.0,"profit_factor":pf,
  "compounded_trade_return":float(eq[-1]-1),"max_drawdown_trade_sequence":dd,
  "open_position_at_end":open_trade,"config":CONFIG,
  "limitations":["single BTC symbol","reconstructed parameters, not author's exact settings",
  "no funding or order-book replay","daily equity is trade-sequence compounding, not intrabar account mark-to-market",
  "fee interpreted as 0.15% per side; slippage assumed 0.05% per side",
  "OHLC stop fills approximate; stop/indicator ordering is deterministic but not tick-accurate"]}
 return report,trades

def main():
 p=argparse.ArgumentParser(); p.add_argument("--data-dir",default="research-data/rsi-hawkes"); p.add_argument("--out",default="research-results/rsi-hawkes")
 a=p.parse_args(); root=Path(a.data_dir); out=Path(a.out); out.mkdir(parents=True,exist_ok=True)
 four=load(root/"btc_4h.csv","4h"); daily=load(root/"btc_1d.csv","1d")
 report,trades=run(four,daily)
 (out/"report.json").write_text(json.dumps(report,indent=2,allow_nan=False)+"\n")
 pd.DataFrame(trades).to_csv(out/"trades.csv",index=False)
 print(json.dumps(report,indent=2,allow_nan=False))
if __name__=="__main__": main()
