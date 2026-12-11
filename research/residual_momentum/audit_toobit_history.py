#!/usr/bin/env python3
"""Read-only availability audit for the published crypto residual-momentum universe.

Fetches hourly Toobit linear USDT perpetual klines for the eight source assets.
No private credentials, account endpoints, or order endpoints are used.
"""
from __future__ import annotations
import json, time, urllib.parse, urllib.request
from datetime import datetime, timezone
from pathlib import Path
import pandas as pd

BASE = "https://api.toobit.com"
ASSETS = ["ADA", "BNB", "BTC", "DOGE", "ETH", "LINK", "LTC", "XRP"]
INTERVAL = "1h"
HOUR_MS = 3_600_000
OUT = Path("research/residual_momentum/data")
OUT.mkdir(parents=True, exist_ok=True)
HEADERS = {"Accept": "application/json", "User-Agent": "toobit-residual-momentum-audit/1.0"}

def get(path: str, params: dict | None = None, retries: int = 5):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode())
            if isinstance(data, dict) and data.get("code") not in (None, 200):
                raise RuntimeError(f"API {data.get('code')}: {data.get('msg')}")
            return data
        except Exception as exc:
            last = exc
            if attempt + 1 < retries:
                time.sleep(min(2 ** attempt, 20))
    raise RuntimeError(str(last))

def iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()

def main():
    info = get("/api/v1/exchangeInfo")
    contracts = info.get("contracts", []) if isinstance(info, dict) else []
    eligible = [
        c for c in contracts
        if c.get("status") == "TRADING"
        and c.get("inverse") is False
        and c.get("quoteAsset") == "USDT"
        and "-SWAP-USDT" in c.get("symbol", "")
    ]
    by_asset = {}
    for c in eligible:
        symbol = c.get("symbol", "")
        for asset in ASSETS:
            if symbol.startswith(asset + "-"):
                by_asset.setdefault(asset, []).append(symbol)

    rows, coverage, errors = [], [], []
    now = int(time.time() * 1000)
    for asset in ASSETS:
        candidates = sorted(set(by_asset.get(asset, [])))
        if not candidates:
            coverage.append({"asset": asset, "status": "NO_ACTIVE_CONTRACT"})
            continue
        # If exchangeInfo contains more than one matching contract, prefer the exact
        # canonical linear swap symbol and audit the rest as alternatives.
        symbol = next((s for s in candidates if s == f"{asset}-SWAP-USDT"), candidates[0])
        count = 0
        seen = set()
        first = last = None
        pages = 0
        try:
            end_cursor = now
            for _ in range(250):
                data = get("/quote/v1/klines", {
                    "symbol": symbol, "interval": INTERVAL,
                    "startTime": 0, "endTime": end_cursor, "limit": 1000
                })
                if not isinstance(data, list) or not data:
                    break
                fresh = []
                for k in data:
                    if not isinstance(k, list) or len(k) < 6:
                        continue
                    ts = int(k[0])
                    if ts not in seen:
                        seen.add(ts)
                        fresh.append(k)
                if not fresh:
                    break
                fresh.sort(key=lambda x: int(x[0]))
                for k in fresh:
                    ts = int(k[0])
                    first = ts if first is None else min(first, ts)
                    last = ts if last is None else max(last, ts)
                    rows.append({
                        "asset": asset, "symbol": symbol, "time": ts,
                        "open": float(k[1]), "high": float(k[2]),
                        "low": float(k[3]), "close": float(k[4]),
                        "volume": float(k[5]),
                        "quote_volume": float(k[7]) if len(k) > 7 else None
                    })
                count += len(fresh)
                pages += 1
                oldest = min(int(k[0]) for k in fresh)
                next_end = oldest - 1
                if next_end >= end_cursor or len(data) < 1000:
                    break
                end_cursor = next_end
                time.sleep(0.10)
            coverage.append({
                "asset": asset, "symbol": symbol, "alternatives": candidates,
                "bars": count, "pages": pages,
                "first_utc": iso(first) if first else None,
                "last_utc": iso(last) if last else None,
                "covers_dev_start_2020": bool(first and first <= 1577836800000),
                "covers_oos_2024_start": bool(first and first <= 1704067200000),
                "reaches_oos_end_2025": bool(last and last >= 1767222000000)
            })
        except Exception as exc:
            errors.append({"asset": asset, "symbol": symbol, "error": str(exc)})
        print(f"{asset}: {count} hourly bars", flush=True)
        time.sleep(0.10)

    bars = pd.DataFrame(rows)
    if not bars.empty:
        bars = bars.drop_duplicates(["symbol", "time"]).sort_values(["symbol", "time"])
        bars.to_csv(OUT / "hourly_ohlcv.csv", index=False)
    report = {
        "strategy_candidate": "crypto_residual_momentum",
        "source_repo": "https://github.com/FionaNi-DS/crypto-residual-momentum",
        "retrieved_utc": datetime.now(timezone.utc).isoformat(),
        "interval": INTERVAL,
        "expected_assets": ASSETS,
        "eligible_active_linear_usdt_contracts": len(eligible),
        "coverage": coverage,
        "errors": errors,
        "limitations": [
            "This is an availability audit, not a strategy backtest.",
            "Only currently active Toobit contracts are discoverable from exchangeInfo; delisted assets may be absent.",
            "A symbol can have a recent listing date and therefore fail the source's 2020-2023 development sample.",
            "Kline availability does not establish historical shortability, funding completeness, or executable fills."
        ]
    }
    (OUT / "availability_audit.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2), flush=True)

if __name__ == "__main__":
    main()
