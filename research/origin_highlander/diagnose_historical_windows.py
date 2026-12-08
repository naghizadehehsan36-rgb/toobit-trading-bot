#!/usr/bin/env python3
"""Probe Toobit public candle endpoints with independent, non-paginated windows."""
from __future__ import annotations
import json, time, urllib.parse, urllib.request, urllib.error
from datetime import datetime, timezone

BASE = "https://api.toobit.com"
SYMBOLS = ["BTC", "SOL", "DOGE"]
WINDOWS = {
    "2025-12": (1765152000000, 1765238400000),
    "2026-01": (1768435200000, 1768521600000),
    "2026-06": (1781481600000, 1781568000000),
    "2026-12": (1796601600000, 1796688000000),
}
INTERVALS = ["1m", "1h"]

def get(path, params):
    url = BASE + path + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "toobit-history-diagnostic/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            raw = r.read().decode("utf-8")
            payload = json.loads(raw)
            return {"http_status": r.status, "url": url, "payload": payload}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:1000]
        return {"http_status": e.code, "url": url, "error": body}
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
           "exchange_info_http": info.get("http_status"), "results": []}
    for base in SYMBOLS:
        symbol = by_base.get(base)
        if not symbol:
            out["results"].append({"base": base, "error": "no active USDT swap symbol found"})
            continue
        for window, (start, end) in WINDOWS.items():
            for interval in INTERVALS:
                for kind in ("ohlcv", "mark"):
                    path = "/quote/v1/klines" if kind == "ohlcv" else "/quote/v1/markPrice/klines"
                    params = ({"symbol": symbol, "interval": interval, "startTime": start, "endTime": end-1, "limit": 1000}
                              if kind == "ohlcv" else
                              {"symbol": symbol, "interval": interval, "from": start, "to": end-1, "limit": 2000})
                    response = get(path, params)
                    result = {"base": base, "symbol": symbol, "window": window,
                              "interval": interval, "kind": kind,
                              "http_status": response.get("http_status")}
                    if "payload" in response:
                        payload = response["payload"]
                        if isinstance(payload, dict) and payload.get("code") not in (None, 200, "200"):
                            result["api_error"] = {"code": payload.get("code"), "msg": payload.get("msg")}
                        result.update(rows_info(payload, kind == "mark"))
                    else:
                        result["error"] = response.get("error")
                    out["results"].append(result)
                    time.sleep(0.08)
    print(json.dumps(out, indent=2, default=str))
    with open("toobit-history-diagnostic.json", "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, default=str)

if __name__ == "__main__":
    main()
