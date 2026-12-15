#!/usr/bin/env python3
"""Measure and download the oldest Toobit USDT-M candle history exposed by the public API.

Read-only: calls public market-data endpoints only. No account keys or trading endpoints.
"""
import argparse, csv, json, time
from datetime import datetime, timezone
from pathlib import Path
import requests

BASE = "https://api.toobit.com"
DEFAULT_SYMBOLS = ["BTC","ETH","SOL","XRP","DOGE","LINK","ADA","LTC","AVAX","TRX","SUI","HBAR"]
INTERVALS = ["5m","15m","30m","1h","2h","4h","1d"]
COLUMNS = ["open_time_ms","open","high","low","close","volume","close_time_ms",
           "quote_volume","trade_count","taker_buy_base_volume","taker_buy_quote_volume"]
STEP_MS = {"5m":300000,"15m":900000,"30m":1800000,"1h":3600000,"2h":7200000,"4h":14400000,"1d":86400000}
S = requests.Session()
S.headers.update({"User-Agent":"toobit-public-history-depth-research/1.0"})

def get(path, params):
    last = None
    for attempt in range(7):
        try:
            r = S.get(BASE + path, params=params, timeout=30)
            if r.status_code in (418,429,500,502,503,504):
                time.sleep(min(2 ** attempt, 30)); continue
            r.raise_for_status()
            payload = r.json()
            if isinstance(payload, dict):
                code = payload.get("code")
                if code not in (None, 200, "200"):
                    raise RuntimeError(f"Toobit API error: {payload}")
                payload = payload.get("data", payload.get("list", []))
            if not isinstance(payload, list):
                raise RuntimeError(f"Unexpected response type: {type(payload).__name__}")
            return payload
        except Exception as exc:
            last = exc
            if attempt == 6: break
            time.sleep(min(2 ** attempt, 30))
    raise RuntimeError(str(last))

def symbols_for(wanted):
    info = get("/api/v1/exchangeInfo", {})
    contracts = info if isinstance(info, list) else info
    found = {}
    # exchangeInfo commonly returns an object with a contracts array
    if isinstance(contracts, dict):
        contracts = contracts.get("contracts", [])
    for c in contracts:
        underlying = str(c.get("underlying") or "").upper()
        symbol = str(c.get("symbol") or "")
        if underlying and c.get("status") == "TRADING" and symbol.endswith("-SWAP-USDT"):
            found[underlying] = symbol
    selected = [found[x] for x in wanted if x in found]
    missing = [x for x in wanted if x not in found]
    return selected, missing

def collect(symbol, interval, start_ms, end_ms, out_dir):
    rows_by_time = {}
    cursor = end_ms
    calls = 0
    stop_reason = "reached_requested_start"
    while cursor >= start_ms:
        batch = get("/quote/v1/klines", {
            "symbol": symbol, "interval": interval,
            "startTime": start_ms, "endTime": cursor, "limit": 1000
        })
        calls += 1
        if not batch:
            stop_reason = "api_returned_empty_page"
            break
        batch = sorted(batch, key=lambda x: int(x[0]))
        fresh = 0
        for row in batch:
            t = int(row[0])
            if start_ms <= t <= cursor and t not in rows_by_time:
                rows_by_time[t] = row[:11]
                fresh += 1
        oldest = int(batch[0][0])
        if fresh == 0 or oldest >= cursor:
            stop_reason = "pagination_stalled"
            break
        if len(batch) < 1000:
            stop_reason = "api_returned_less_than_page_limit"
            break
        cursor = oldest - 1
        time.sleep(0.12)

    ordered = [rows_by_time[t] for t in sorted(rows_by_time)]
    safe = symbol.replace("/", "_")
    path = out_dir / f"{safe}_{interval}.csv"
    if ordered:
        with path.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f); w.writerow(COLUMNS); w.writerows(ordered)
        ts = [int(x[0]) for x in ordered]
        step = STEP_MS[interval]
        gaps = sum(1 for a,b in zip(ts, ts[1:]) if b-a != step)
        first = datetime.fromtimestamp(ts[0]/1000, timezone.utc).isoformat()
        last = datetime.fromtimestamp(ts[-1]/1000, timezone.utc).isoformat()
    else:
        first = last = None
        gaps = 0
    return {
        "symbol":symbol, "interval":interval, "bars":len(ordered),
        "first_utc":first, "last_utc":last, "gap_count":gaps,
        "requests":calls, "stop_reason":stop_reason,
        "csv":str(path) if ordered else None
    }

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--start", default="2022-01-01", help="Earliest date to request, UTC YYYY-MM-DD")
    p.add_argument("--end", default=None, help="Last date UTC YYYY-MM-DD; defaults to now")
    p.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    p.add_argument("--intervals", default=",".join(INTERVALS))
    p.add_argument("--out", default="artifacts/toobit-history-depth")
    a = p.parse_args()
    start_ms = int(datetime.strptime(a.start, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()*1000)
    if a.end:
        end_ms = int(datetime.strptime(a.end, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()*1000) + 86400000 - 1
    else:
        end_ms = int(time.time()*1000)
    out = Path(a.out); data_dir = out / "data"; data_dir.mkdir(parents=True, exist_ok=True)
    wanted = [x.strip().upper() for x in a.symbols.split(",") if x.strip()]
    intervals = [x.strip() for x in a.intervals.split(",") if x.strip()]
    symbols, missing = symbols_for(wanted)
    results = []
    for symbol in symbols:
        for interval in intervals:
            if interval not in STEP_MS:
                raise SystemExit(f"Unsupported interval: {interval}")
            print(f"COLLECT {symbol} {interval}", flush=True)
            try:
                result = collect(symbol, interval, start_ms, end_ms, data_dir)
            except Exception as exc:
                result = {"symbol":symbol, "interval":interval, "error":str(exc), "bars":0}
            results.append(result)
            print(json.dumps(result), flush=True)
    report = {
        "source":"Toobit public USDT-M GET /quote/v1/klines",
        "requested_start_utc":datetime.fromtimestamp(start_ms/1000,timezone.utc).isoformat(),
        "requested_end_utc":datetime.fromtimestamp(end_ms/1000,timezone.utc).isoformat(),
        "symbols_requested":wanted, "symbols_not_found_or_not_trading":missing,
        "intervals_requested":intervals, "results":results
    }
    (out/"history_depth_report.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
    print("FINAL_REPORT",json.dumps(report),flush=True)

if __name__ == "__main__":
    main()
