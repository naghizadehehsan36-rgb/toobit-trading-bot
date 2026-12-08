#!/usr/bin/env python3
"""Probe Toobit historical OHLCV boundaries and Mark Price from/to semantics."""
from __future__ import annotations
import json, time, urllib.parse, urllib.request, urllib.error
from datetime import datetime, timezone

BASE = "https://api.toobit.com"
SYMBOLS = ["BTC", "SOL", "DOGE"]
DAY_MS = 86_400_000
def ms(day: str) -> int:
    return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)

# One-day OHLCV requests around the previously observed July 2026 boundary.
OHLCV_DAYS = ["2026-07-01", "2026-07-13", "2026-07-14", "2026-07-15",
              "2026-07-16", "2026-07-17", "2026-08-01"]
INTERVALS = ["1m", "1h"]
# Keep "to" fixed while moving "from" to test whether the lower bound is honored.
MARK_FIXED_TO = ms("2026-12-08") - 1
MARK_FROM_VALUES = ["2026-09-15", "2026-11-01", "2026-12-01", "2026-12-06"]
# Keep "from" fixed while moving "to" to test the upper bound.
MARK_FIXED_FROM = ms("2026-09-15")
MARK_TO_VALUES = ["2026-09-16", "2026-10-15", "2026-11-15", "2026-12-08"]

def get(path, params):
    url = BASE + path + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "toobit-history-diagnostic/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            payload = json.loads(r.read().decode("utf-8"))
            return {"http_status": r.status, "url": url, "payload": payload}
    except urllib.error.HTTPError as e:
        return {"http_status": e.code, "url": url, "error": e.read().decode("utf-8", "replace")[:1000]}
    except Exception as e:
        return {"http_status": None, "url": url, "error": repr(e)}

def rows_info(payload, mark=False):
    data = payload.get("data") if mark and isinstance(payload, dict) else payload
    if isinstance(data, dict):
        data = data.get("list", data.get("rows", []))
    if not isinstance(data, list):
        return {"rows": None, "shape": type(data).__name__, "sample": str(payload)[:500]}
    times = []
    for row in data:
        try:
            v = row.get("time", row.get("t", row.get("curId"))) if isinstance(row, dict) else row[0]
            times.append(int(v))
        except Exception:
            pass
    return {
        "rows": len(data),
        "first_open_ms": min(times) if times else None,
        "last_open_ms": max(times) if times else None,
        "first_open_utc": datetime.fromtimestamp(min(times)/1000, timezone.utc).isoformat() if times else None,
        "last_open_utc": datetime.fromtimestamp(max(times)/1000, timezone.utc).isoformat() if times else None,
        "sample": data[0] if data else None,
    }

def record(out, base, symbol, test, interval, response, mark=False):
    item = {"base": base, "symbol": symbol, "test": test, "interval": interval,
            "http_status": response.get("http_status")}
    if "payload" in response:
        payload = response["payload"]
        if isinstance(payload, dict) and payload.get("code") not in (None, 200, "200"):
            item["api_error"] = {"code": payload.get("code"), "msg": payload.get("msg")}
        item.update(rows_info(payload, mark))
    else:
        item["error"] = response.get("error")
    out["results"].append(item)

def main():
    info = get("/api/v1/exchangeInfo", {})
    p = info.get("payload", {})
    contracts = p.get("contracts", []) if isinstance(p, dict) else []
    by_base = {}
    for c in contracts:
        if not isinstance(c, dict) or c.get("status") != "TRADING":
            continue
        sym = c.get("symbol", "")
        underlying = c.get("underlying")
        base_asset = c.get("baseAsset") or c.get("baseCoin")
        base = underlying or (base_asset.split("-")[0] if isinstance(base_asset, str) and "-SWAP-USDT" in base_asset else sym.split("-")[0])
        if isinstance(base, str) and sym.endswith("-SWAP-USDT"):
            by_base[base.upper()] = sym
    out = {"generated_at_utc": datetime.now(timezone.utc).isoformat(),
           "exchange_info_http": info.get("http_status"),
           "test_design": {
               "ohlcv": "One-day windows around July 2026 boundary; startTime/endTime both supplied.",
               "mark_fixed_to": datetime.fromtimestamp(MARK_FIXED_TO/1000, timezone.utc).isoformat(),
               "mark_from_values": MARK_FROM_VALUES,
               "mark_fixed_from": datetime.fromtimestamp(MARK_FIXED_FROM/1000, timezone.utc).isoformat(),
               "mark_to_values": MARK_TO_VALUES
           }, "results": []}
    for base in SYMBOLS:
        symbol = by_base.get(base)
        if not symbol:
            out["results"].append({"base": base, "error": "no active USDT swap symbol found"})
            continue
        for day in OHLCV_DAYS:
            start, end = ms(day), ms(day) + DAY_MS - 1
            for interval in INTERVALS:
                response = get("/quote/v1/klines", {
                    "symbol": symbol, "interval": interval,
                    "startTime": start, "endTime": end, "limit": 1000})
                record(out, base, symbol, {"kind":"ohlcv_day","day":day,
                       "start_ms":start,"end_ms":end}, interval, response)
                time.sleep(0.06)
        for interval in INTERVALS:
            for from_day in MARK_FROM_VALUES:
                start = ms(from_day)
                response = get("/quote/v1/markPrice/klines", {
                    "symbol":symbol,"interval":interval,"from":start,
                    "to":MARK_FIXED_TO,"limit":2000})
                record(out,base,symbol,{"kind":"mark_vary_from","from":from_day,
                       "to_fixed_utc":datetime.fromtimestamp(MARK_FIXED_TO/1000,timezone.utc).isoformat()},
                       interval,response,True)
                time.sleep(0.06)
            for to_day in MARK_TO_VALUES:
                end = ms(to_day)-1
                response = get("/quote/v1/markPrice/klines", {
                    "symbol":symbol,"interval":interval,"from":MARK_FIXED_FROM,
                    "to":end,"limit":2000})
                record(out,base,symbol,{"kind":"mark_vary_to",
                       "from_fixed_utc":datetime.fromtimestamp(MARK_FIXED_FROM/1000,timezone.utc).isoformat(),
                       "to":to_day},interval,response,True)
                time.sleep(0.06)
    print(json.dumps(out, indent=2, default=str))
    with open("toobit-history-diagnostic.json","w",encoding="utf-8") as f:
        json.dump(out,f,indent=2,default=str)

if __name__ == "__main__":
    main()
