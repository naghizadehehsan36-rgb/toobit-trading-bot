#!/usr/bin/env python3
"""Read-only public Toobit history collector for all three live strategies.

No credentials, account endpoints, order endpoints, or production execution imports.
"""
from __future__ import annotations
import argparse, csv, json, time, urllib.parse, urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = "https://api.toobit.com"
KLINE_PATH = "/quote/v1/klines"
FUNDING_PATH = "/api/v1/futures/historyFundingRate"
UNIVERSE = ("BTC", "DOGE", "ETH", "HYPE", "LINK", "SOL", "SUI", "VVV", "XPL", "XRP", "ZEC")
HOUR_MS = 3_600_000
TWELVE_HOURS_MS = 12 * HOUR_MS

def to_ms(value: str, end: bool = False) -> int:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    if end: dt = dt.replace(hour=23, minute=59, second=59, microsecond=999000)
    return int(dt.timestamp() * 1000)

def get_json(path: str, params: dict) -> object:
    url = BASE + path + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "toobit-three-strategy-research/1.0"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception:
            if attempt == 4: raise
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("unreachable")

def fetch_klines(symbol: str, interval: str, start_ms: int, end_ms: int) -> list[list]:
    step = HOUR_MS if interval == "1h" else TWELVE_HOURS_MS
    rows: dict[int, list] = {}
    page_end = end_ms
    while page_end >= start_ms:
        payload = get_json(KLINE_PATH, {
            "symbol": symbol, "interval": interval, "startTime": start_ms,
            "endTime": page_end, "limit": 1000,
        })
        if not isinstance(payload, list):
            raise RuntimeError(f"Unexpected {symbol} {interval} response: {str(payload)[:300]}")
        batch = [r for r in payload if isinstance(r, list) and len(r) >= 8]
        if not batch: break
        for row in batch: rows[int(row[0])] = row
        oldest = min(int(r[0]) for r in batch)
        if oldest <= start_ms or len(batch) < 1000: break
        next_end = oldest - 1
        if next_end >= page_end: raise RuntimeError(f"Pagination stalled for {symbol} {interval}")
        page_end = next_end
        time.sleep(0.12)
    return [rows[k] for k in sorted(rows) if start_ms <= k <= end_ms and k + step <= end_ms + step]

def write_klines(path: Path, rows: list[list]) -> dict:
    headers = ["open_time_ms","open","high","low","close","volume","close_time_ms","quote_volume","trade_count","taker_buy_base_volume","taker_buy_quote_volume"]
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=headers); w.writeheader()
        for r in rows:
            w.writerow({k: r[i] if i < len(r) else "" for i,k in enumerate(headers)})
    return {"count": len(rows), "first_open_ms": int(rows[0][0]) if rows else None,
            "last_open_ms": int(rows[-1][0]) if rows else None}

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--start", default="2020-01-01")
    ap.add_argument("--end", default=datetime.now(timezone.utc).date().isoformat())
    ap.add_argument("--out", default="research-data")
    args=ap.parse_args()
    start_ms,end_ms=to_ms(args.start),to_ms(args.end,True)
    if end_ms <= start_ms: raise SystemExit("--end must be later than --start")
    out=Path(args.out); out.mkdir(parents=True,exist_ok=True)
    coverage={}
    for coin in UNIVERSE:
        symbol=f"{coin}-SWAP-USDT"
        rows=fetch_klines(symbol,"12h",start_ms,end_ms)
        coverage[f"{symbol}:12h"]=write_klines(out/f"toobit_12h_{coin}.csv",rows)
    btc=fetch_klines("BTC-SWAP-USDT","1h",start_ms,end_ms)
    coverage["BTC-SWAP-USDT:1h"]=write_klines(out/"toobit_1h_BTC.csv",btc)
    funding_status="unavailable"; funding_count=0; funding_first=None; funding_last=None
    try:
        payload=get_json(FUNDING_PATH,{"symbol":"BTC-SWAP-USDT","limit":1000})
        if not isinstance(payload,list): raise RuntimeError("Unexpected funding response")
        rows=[x for x in payload if isinstance(x,dict) and x.get("id") is not None]
        rows.sort(key=lambda x:int(x.get("settleTime",0)))
        if rows:
            with (out/"toobit_funding_BTC.csv").open("w",newline="",encoding="utf-8") as f:
                fields=["id","symbol","settle_time_ms","settle_rate","period"]
                w=csv.DictWriter(f,fieldnames=fields);w.writeheader()
                for x in rows:w.writerow({"id":x.get("id"),"symbol":x.get("symbol"),"settle_time_ms":x.get("settleTime"),"settle_rate":x.get("settleRate"),"period":x.get("period")})
            funding_count=len(rows);funding_first=rows[0].get("settleTime");funding_last=rows[-1].get("settleTime")
            funding_status="latest_page_only" if len(rows)>=1000 else "available_records_exhausted"
    except Exception as exc:
        funding_status=f"unavailable:{type(exc).__name__}:{str(exc)[:160]}"
    manifest={"source":"Toobit public USDT-M Futures market data","requested_start_utc":args.start,
        "requested_end_utc":args.end,"universe":list(UNIVERSE),"coverage":coverage,
        "funding":{"records":funding_count,"status":funding_status,"first_settle_ms":funding_first,"last_settle_ms":funding_last},
        "safety":"public read-only market-data endpoints only; no secrets, accounts, orders, leverage or position endpoints"}
    (out/"three_strategy_manifest.json").write_text(json.dumps(manifest,indent=2),encoding="utf-8")
    print(json.dumps(manifest,indent=2))
if __name__=="__main__":main()
