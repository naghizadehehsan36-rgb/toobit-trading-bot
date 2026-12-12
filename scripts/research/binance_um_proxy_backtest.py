#!/usr/bin/env python3
"""Six-month Binance USD-M 5m proxy data; explicitly NOT Toobit candles."""
import argparse, importlib.util, io, json, zipfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
import pandas as pd
import requests

SYMBOLS=["BTC","ETH","SOL","XRP","DOGE","LINK","ADA","LTC","AVAX","TRX","SUI","HBAR"]
BASE="https://data.binance.vision"
SESSION=requests.Session()
SESSION.headers["User-Agent"]="UniversalMACD-research-proxy/1.0"
COLS=["open_time","open","high","low","close","volume","close_time","quote_volume","trade_count","taker_buy_base_volume","taker_buy_quote_volume","ignore"]

def download_zip(url):
    r=SESSION.get(url,timeout=60)
    if r.status_code==404: return None
    r.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        names=[n for n in z.namelist() if n.lower().endswith(".csv")]
        if not names: raise RuntimeError("ZIP contains no CSV: "+url)
        raw=pd.read_csv(z.open(names[0]))
    if len(raw.columns)==12 and str(raw.columns[0]).lower() in ("open_time","open time","open_time_ms"):
        raw.columns=COLS
    elif len(raw.columns)==12:
        raw.columns=COLS
    else:
        raise RuntimeError(f"Unexpected columns {len(raw.columns)} in {url}")
    return raw

def load_symbol(sym,start_ms,end_ms):
    pair=sym+"USDT"; parts=[]; missing=[]
    start=pd.to_datetime(start_ms,unit="ms",utc=True)
    end=pd.to_datetime(end_ms,unit="ms",utc=True)
    months=pd.period_range(start=start.tz_localize(None).to_period("M"),end=end.tz_localize(None).to_period("M"),freq="M")\n    current_month=pd.Timestamp.now(tz="UTC").to_period("M")\n    months=[m for m in months if m < current_month]
    for m in months:
        ym=str(m)
        url=f"{BASE}/data/futures/um/monthly/klines/{pair}/5m/{pair}-5m-{ym}.zip"
        try:
            x=download_zip(url)
            if x is None: missing.append(url)
            elif len(x): parts.append(x)
        except Exception as e: missing.append(url+" ERROR "+str(e))
    # Daily archives cover the current, not-yet-published monthly segment.
    day=max(start.date(), datetime.now(timezone.utc).date().replace(day=1))
    last=datetime.now(timezone.utc).date()
    while day<=last:
        ds=day.isoformat()
        url=f"{BASE}/data/futures/um/daily/klines/{pair}/5m/{pair}-5m-{ds}.zip"
        try:
            x=download_zip(url)
            if x is None: missing.append(url)
            elif len(x): parts.append(x)
        except Exception as e: missing.append(url+" ERROR "+str(e))
        day+=timedelta(days=1)
    if not parts: return None,{"symbol":sym,"bars":0,"missing_archives":missing,"error":"No Binance archive data"}
    df=pd.concat(parts,ignore_index=True)
    df["open_time"]=pd.to_numeric(df["open_time"],errors="coerce")
    # Binance futures archive timestamps are milliseconds; guard against unit drift.
    df=df[df["open_time"].between(start_ms,end_ms)].copy()
    df=df.drop_duplicates("open_time").sort_values("open_time")
    df["open_time_ms"]=df["open_time"].astype("int64")
    df["close_time_ms"]=pd.to_numeric(df["close_time"],errors="coerce").fillna(0).astype("int64")
    out=pd.DataFrame({
      "open_time_ms":df["open_time_ms"],"open":df["open"],"high":df["high"],"low":df["low"],"close":df["close"],
      "volume":df["volume"],"close_time_ms":df["close_time_ms"],"quote_volume":df["quote_volume"],
      "trade_count":df["trade_count"],"taker_buy_base_volume":df["taker_buy_base_volume"],
      "taker_buy_quote_volume":df["taker_buy_quote_volume"]})
    ts=out.open_time_ms.tolist()
    expected=max(0,(end_ms-start_ms)//300000+1)
    gaps=sum(b-a!=300000 for a,b in zip(ts,ts[1:]))
    first=ts[0] if ts else None; last=ts[-1] if ts else None
    coverage={"symbol":sym,"binance_symbol":pair,"bars":len(out),"expected_bars":expected,
      "coverage_ratio":round(len(out)/expected,6) if expected else 0,"gap_count":gaps,
      "first_utc":datetime.fromtimestamp(first/1000,timezone.utc).isoformat() if first else None,
      "last_utc":datetime.fromtimestamp(last/1000,timezone.utc).isoformat() if last else None,
      "missing_archives":missing}
    return out,coverage

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--symbols",default=",".join(SYMBOLS))
    p.add_argument("--fee",type=float,default=.0006)
    p.add_argument("--slippage",type=float,default=.0005)
    a=p.parse_args()
    end_ms=(int(datetime.now(timezone.utc).timestamp()*1000)//300000)*300000-1
    end_dt=pd.Timestamp(end_ms,unit="ms",tz="UTC")
    start_dt=end_dt-pd.DateOffset(months=6)
    start_ms=int(start_dt.timestamp()*1000)
    out=Path("artifacts/universalmacd-binance-proxy"); data=out/"data"
    data.mkdir(parents=True,exist_ok=True)
    spec=importlib.util.spec_from_file_location("toobit_bt","scripts/research/universalmacd_toobit_backtest.py")
    bt=importlib.util.module_from_spec(spec); spec.loader.exec_module(bt)
    coverage=[]; results=[]; trades=[]; symbols=[s.strip().upper() for s in a.symbols.split(",") if s.strip()]
    for sym in symbols:
        print("Downloading Binance UM",sym,"six-month 5m")
        frame,meta=load_symbol(sym,start_ms,end_ms); coverage.append(meta)
        if frame is None: continue
        path=data/(sym+"USDT_5m.csv"); frame.to_csv(path,index=False)
        for label,corrected in (("upstream_defaults",False),("corrected_sell_range",True)):
            metrics,log=bt.backtest(frame,corrected,a.fee,a.slippage)
            results.append({"symbol":sym,"variant":label,**metrics})
            for t in log: t.update({"symbol":sym,"variant":label}); trades.append(t)
            print(sym,label,"bars",len(frame),"trades",metrics["trades"],"PF",metrics["profit_factor"])
    comparison=[]
    for label in ("upstream_defaults","corrected_sell_range"):
        subset=[t for t in trades if t["variant"]==label]
        gp=sum(t["net_pnl_on_initial_equity"] for t in subset if t["net_pnl_on_initial_equity"]>0)
        gl=-sum(t["net_pnl_on_initial_equity"] for t in subset if t["net_pnl_on_initial_equity"]<0)
        rr=[r for r in results if r["variant"]==label]
        comparison.append({"variant":label,"trades":len(subset),"wins":sum(t["net_pnl_on_initial_equity"]>0 for t in subset),
          "profit_factor":gp/gl if gl else (None if gp==0 else "Infinity"),
          "mean_symbol_return_pct":sum(x["net_return_pct"] for x in rr)/max(1,len(rr)),
          "fee_per_side":a.fee,"slippage_per_side":a.slippage,"funding_included":False,"leverage":1})
    complete=(len(coverage)==len(symbols) and all(x.get("bars",0)>0 and x.get("gap_count")==0 and
      x.get("coverage_ratio",0)>=.995 and x.get("missing_archives")==[] for x in coverage))
    report={"strategy":"UniversalMACD","timeframe":"5m","venue":"Binance USD-M perpetual",
      "data_source":"Binance official public data archive (data.binance.vision)",
      "is_toobit_data":False,"is_toobit_backtest":False,
      "requested_start_utc":start_dt.isoformat(),"requested_end_utc":end_dt.isoformat(),
      "coverage_complete_for_requested_range":complete,
      "backtest_valid_for_six_month_binance_proxy":complete,
      "coverage_warning":None if complete else "One or more symbols have missing archive files, incomplete coverage, or timestamp gaps. Treat metrics as exploratory; inspect coverage.json.",
      "assumptions":{"fee_per_side":a.fee,"slippage_per_side":a.slippage,"leverage":1,
        "funding_included":False,"fills":"next candle open","same_candle_stop_and_roi":"stoploss-first"},
      "coverage":coverage,"results_by_symbol":results,"comparison":comparison}
    (out/"report.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
    (out/"coverage.json").write_text(json.dumps(coverage,indent=2),encoding="utf-8")
    pd.DataFrame(results).to_csv(out/"results_by_symbol.csv",index=False)
    pd.DataFrame(trades).to_csv(out/"trades.csv",index=False)
    print("FINAL",json.dumps({"complete":complete,"comparison":comparison,"coverage":coverage},indent=2))
    if not results: raise SystemExit("No backtests completed; no archive data available")
if __name__=="__main__": main()
