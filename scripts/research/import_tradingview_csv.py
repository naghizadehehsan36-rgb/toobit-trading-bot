#!/usr/bin/env python3
"""Normalize TradingView chart CSV exports into the Toobit research OHLCV schema.

This does not alter prices or synthesize missing bars. It validates the six-month
5m window and reports gaps/duplicates so the backtest can reject incomplete input.
"""
import argparse
import json
from pathlib import Path
import pandas as pd

STEP_MS = 5 * 60 * 1000
OUT_COLS = ["open_time_ms","open","high","low","close","volume","close_time_ms",
            "quote_volume","trade_count","taker_buy_base_volume","taker_buy_quote_volume"]

ALIASES = {
    "time": ["time", "date", "datetime", "timestamp"],
    "open": ["open"], "high": ["high"], "low": ["low"], "close": ["close"],
    "volume": ["volume", "vol"],
}

def find_col(columns, names):
    lut = {str(c).strip().lower(): c for c in columns}
    for name in names:
        if name in lut:
            return lut[name]
    return None

def to_ms(values):
    numeric = pd.to_numeric(values, errors="coerce")
    if numeric.notna().mean() > 0.95:
        med = numeric.dropna().abs().median()
        if med > 1e14: return numeric.astype("Int64") // 1_000_000
        if med > 1e11: return numeric.astype("Int64")
        if med > 1e8: return numeric.astype("Int64") * 1000
    dt = pd.to_datetime(values, utc=True, errors="coerce")
    return (dt.astype("int64") // 1_000_000).where(dt.notna())

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--input", required=True, help="TradingView CSV export")
    p.add_argument("--output", required=True, help="Normalized CSV path")
    p.add_argument("--symbol", required=True, help="Toobit symbol, e.g. BTC-SWAP-USDT")
    p.add_argument("--months", type=int, default=6)
    p.add_argument("--end", default=None, help="UTC end date YYYY-MM-DD; defaults to latest candle")
    a=p.parse_args()

    raw=pd.read_csv(a.input)
    cols={k:find_col(raw.columns,v) for k,v in ALIASES.items()}
    missing=[k for k,v in cols.items() if v is None and k != "volume"]
    if missing:
        raise SystemExit(f"Missing required TradingView columns {missing}; found: {list(raw.columns)}")
    df=pd.DataFrame()
    df["open_time_ms"]=to_ms(raw[cols["time"]])
    for k in ("open","high","low","close"):
        df[k]=pd.to_numeric(raw[cols[k]],errors="coerce")
    df["volume"]=pd.to_numeric(raw[cols["volume"]],errors="coerce").fillna(0) if cols["volume"] else 0
    df=df.dropna(subset=["open_time_ms","open","high","low","close"]).copy()
    df["open_time_ms"]=df["open_time_ms"].astype("int64")
    df=df.sort_values("open_time_ms").drop_duplicates("open_time_ms",keep="last").reset_index(drop=True)
    if df.empty: raise SystemExit("No valid OHLC rows found")
    end_ms=int(pd.Timestamp(a.end,tz="UTC").timestamp()*1000)+STEP_MS-1 if a.end else int(df.open_time_ms.max())+STEP_MS-1
    start_ms=int((pd.Timestamp(end_ms,unit="ms",tz="UTC")-pd.DateOffset(months=a.months)).timestamp()*1000)
    df=df[(df.open_time_ms>=start_ms)&(df.open_time_ms<=end_ms)].copy()
    if df.empty: raise SystemExit("No rows in requested date window")
    ts=df.open_time_ms.tolist()
    gaps=[{"after_ms":x,"before_ms":y,"missing_5m_bars":max(0,(y-x)//STEP_MS-1)}
          for x,y in zip(ts,ts[1:]) if y-x!=STEP_MS]
    out=pd.DataFrame({
      "open_time_ms":df.open_time_ms,"open":df.open,"high":df.high,"low":df.low,"close":df.close,
      "volume":df.volume,"close_time_ms":df.open_time_ms+STEP_MS-1,
      "quote_volume":0,"trade_count":0,"taker_buy_base_volume":0,"taker_buy_quote_volume":0
    },columns=OUT_COLS)
    path=Path(a.output); path.parent.mkdir(parents=True,exist_ok=True); out.to_csv(path,index=False)
    first=pd.to_datetime(ts[0],unit="ms",utc=True).isoformat()
    last=pd.to_datetime(ts[-1],unit="ms",utc=True).isoformat()
    expected=(end_ms-start_ms)//STEP_MS+1
    report={"symbol":a.symbol,"input":a.input,"output":str(path),"timeframe":"5m",
      "requested_months":a.months,"requested_start_utc":pd.to_datetime(start_ms,unit="ms",utc=True).isoformat(),
      "requested_end_utc":pd.to_datetime(end_ms,unit="ms",utc=True).isoformat(),
      "first_candle_utc":first,"last_candle_utc":last,"bars":len(out),"expected_bars":expected,
      "coverage_ratio":round(len(out)/expected,6),"gap_count":len(gaps),
      "missing_bars_estimate":sum(g["missing_5m_bars"] for g in gaps),
      "valid_for_full_period_backtest":bool(len(out)>=expected*0.995 and len(gaps)==0 and ts[0]<=start_ms+STEP_MS and ts[-1]>=end_ms-STEP_MS*2),
      "gaps":gaps[:100]}
    report_path=path.with_suffix(".coverage.json")
    report_path.write_text(json.dumps(report,indent=2),encoding="utf-8")
    print(json.dumps(report,indent=2))
    if not report["valid_for_full_period_backtest"]:
        raise SystemExit("Coverage validation failed; do not treat this file as a complete six-month sample.")

if __name__=="__main__": main()
