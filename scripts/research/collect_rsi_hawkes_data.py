#!/usr/bin/env python3
"""Read-only Toobit BTC 4h + 1d historical data collector."""
import argparse, csv, json, time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BASE="https://api.toobit.com"
SYMBOL="BTC-SWAP-USDT"
INTERVAL_MS={"4h":14_400_000,"1d":86_400_000}

def get_json(path, params):
    url=f"{BASE}{path}?{urlencode(params)}"
    req=Request(url,headers={"User-Agent":"toobit-rsi-hawkes-research/1.0"})
    for n in range(5):
        try:
            with urlopen(req,timeout=30) as r: return json.loads(r.read().decode())
        except Exception:
            if n==4: raise
            time.sleep(1.5*(n+1))

def collect(interval,start,end):
    step=INTERVAL_MS[interval]; rows={}
    # Keep each query below the 1000-candle API limit.
    cursor=start
    while cursor<end:
        stop=min(cursor+step*900,end)
        page=get_json("/quote/v1/klines",{"symbol":SYMBOL,"interval":interval,
             "startTime":cursor,"endTime":stop,"limit":1000})
        if not isinstance(page,list): raise RuntimeError(f"Unexpected {interval} response")
        for row in page:
            if isinstance(row,list) and len(row)>=6:
                ts=int(row[0])
                if cursor<=ts<stop: rows[ts]=row[:6]
        cursor=stop; time.sleep(.15)
    return [rows[k] for k in sorted(rows)]

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--days",type=int,default=730)
    p.add_argument("--output",default="research-data/rsi-hawkes")
    a=p.parse_args()
    if not 180<=a.days<=1095: raise SystemExit("--days must be 180..1095")
    end=datetime.now(timezone.utc).replace(minute=0,second=0,microsecond=0)
    start=end-timedelta(days=a.days)
    lo,hi=int(start.timestamp()*1000),int(end.timestamp()*1000)
    out=Path(a.output); out.mkdir(parents=True,exist_ok=True)
    manifest={"source":"Toobit public USDT-M futures API","symbol":SYMBOL,
              "requested_days":a.days,"requested_start_utc":start.isoformat(),
              "requested_end_utc":end.isoformat(),"intervals":{}}
    for interval in ("4h","1d"):
        rows=collect(interval,lo,hi); step=INTERVAL_MS[interval]
        expected=a.days*(6 if interval=="4h" else 1)
        minimum=180*(6 if interval=="4h" else 1)
        if len(rows)<minimum:
            raise RuntimeError(
                f"Insufficient {interval} history: {len(rows)} rows; "
                f"at least {minimum} rows (about 180 days) are required")
        times=[int(r[0]) for r in rows]
        gaps=sum(1 for x,y in zip(times,times[1:]) if y-x!=step)
        if gaps: raise RuntimeError(f"{interval} history has {gaps} missing intervals; refusing to interpolate")
        actual_days=(times[-1]-times[0])/86_400_000
        if actual_days<179:
            raise RuntimeError(f"{interval} actual coverage is only {actual_days:.1f} days; at least 179 days are required")
        if len(rows)<expected-4:
            print(f"WARNING: Toobit returned {len(rows)} {interval} candles "
                  f"(about {actual_days:.1f} days), fewer than the requested "
                  f"{a.days} days. Backtest will use the actual available window.")
        with (out/f"btc_{interval}.csv").open("w",newline="") as f:
            w=csv.writer(f); w.writerow(["open_time_ms","open","high","low","close","volume"])
            w.writerows(rows)
        manifest["intervals"][interval]={"rows":len(rows),
          "expected_rows":expected,"actual_coverage_days":round(actual_days,2),
          "first_utc":datetime.fromtimestamp(times[0]/1000,timezone.utc).isoformat(),
          "last_utc":datetime.fromtimestamp(times[-1]/1000,timezone.utc).isoformat(),
          "missing_intervals":gaps}
    (out/"manifest.json").write_text(json.dumps(manifest,indent=2)+"\n")
    print(json.dumps(manifest,indent=2))
if __name__=="__main__": main()
