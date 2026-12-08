#!/usr/bin/env python3
"""Download public Toobit USDT-M historical candles for isolated research.

No credentials or account endpoints are used. Output is written to a caller-
provided directory and is intended for a GitHub Actions artifact, not Git.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE_URL = "https://api.toobit.com"
UNIVERSE = ["BTC", "SOL", "SUI", "XRP", "DOGE", "LTC", "AVAX",
            "ADA", "XLM", "LINK", "HBAR", "TRX", "TON"]
INTERVAL_MS = {"1m": 60_000, "1h": 3_600_000}
KLINE_COLUMNS = ["open_time", "open", "high", "low", "close", "volume",
                 "deprecated", "quote_volume", "trade_count",
                 "taker_buy_base_volume", "taker_buy_quote_volume"]


class ApiError(RuntimeError):
    pass


def get_json(path: str, params: dict | None = None, retries: int = 5):
    query = urllib.parse.urlencode(params or {})
    url = f"{BASE_URL}{path}" + (f"?{query}" if query else "")
    last_error = None
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={"User-Agent": "toobit-origin-highlander-research/0.1"})
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if isinstance(payload, dict) and payload.get("code") not in (None, 200, "200"):
                raise ApiError(f"{path}: API code={payload.get('code')} msg={payload.get('msg')}")
            return payload
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ApiError) as exc:
            last_error = exc
            if attempt + 1 == retries:
                break
            time.sleep(min(2 ** attempt, 15))
    raise ApiError(f"request failed {url}: {last_error}")


def contract_map():
    payload = get_json("/api/v1/exchangeInfo")
    contracts = payload.get("contracts") if isinstance(payload, dict) else None
    if not isinstance(contracts, list):
        raise ApiError("exchangeInfo response has no contracts[]; refusing to guess symbol format")
    found = {}
    for item in contracts:
        if not isinstance(item, dict):
            continue
        symbol = item.get("symbol")
        # Futures exchangeInfo uses baseAsset values such as "BTC-SWAP-USDT";
        # the underlying field is the canonical base ticker ("BTC").
        underlying = item.get("underlying")
        base_asset = item.get("baseAsset") or item.get("baseCoin")
        quote = item.get("quoteAsset") or item.get("quoteCoin")
        status = item.get("status")
        if isinstance(underlying, str) and underlying:
            base = underlying
        elif isinstance(base_asset, str) and base_asset.endswith("-SWAP-USDT"):
            base = base_asset.split("-")[0]
        elif isinstance(symbol, str) and symbol.endswith("-SWAP-USDT"):
            base = symbol.split("-")[0]
        else:
            base = base_asset
        if isinstance(base, str) and (quote in (None, "USDT")) and status == "TRADING" and isinstance(symbol, str) and symbol.endswith("-SWAP-USDT"):
            found[base.upper()] = {"symbol": symbol, "status": status, "raw": item}
    return found


def fetch_klines(symbol: str, interval: str, start_ms: int, end_ms: int):
    step = INTERVAL_MS[interval]
    cursor_end = end_ms - 1
    rows = []
    while cursor_end >= start_ms:
        chunk = get_json("/quote/v1/klines", {
            "symbol": symbol, "interval": interval,
            "startTime": start_ms, "endTime": cursor_end, "limit": 1000,
        })
        if not isinstance(chunk, list):
            raise ApiError(f"unexpected kline response for {symbol} {interval}")
        if not chunk:
            break
        new_rows = [
            r for r in chunk
            if isinstance(r, list) and r
            and start_ms <= int(r[0]) <= cursor_end
        ]
        if not new_rows:
            raise ApiError(f"backward pagination stalled for {symbol} {interval} at {cursor_end}")
        rows.extend(new_rows)
        oldest_open = min(int(r[0]) for r in new_rows)
        if oldest_open <= start_ms:
            break
        next_end = oldest_open - 1
        if next_end >= cursor_end:
            raise ApiError(f"non-advancing backward pagination for {symbol} {interval}")
        cursor_end = next_end
        time.sleep(0.12)
    dedup = {int(r[0]): r for r in rows}
    return [dedup[k] for k in sorted(dedup) if k + step <= end_ms]


def fetch_mark_klines(symbol: str, interval: str, start_ms: int, end_ms: int):
    step = INTERVAL_MS[interval]
    cursor_end = end_ms - 1
    rows = []

    def row_time(row):
        return int(row.get("time", row.get("t", row.get("curId"))))

    while cursor_end >= start_ms:
        payload = get_json("/quote/v1/markPrice/klines", {
            "symbol": symbol, "interval": interval,
            "from": start_ms, "to": cursor_end, "limit": 2000,
        })
        chunk = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(chunk, list):
            raise ApiError(f"unexpected mark kline response for {symbol} {interval}")
        if not chunk:
            break
        new_rows = [
            r for r in chunk if isinstance(r, dict)
            and start_ms <= row_time(r) <= cursor_end
        ]
        if not new_rows:
            raise ApiError(f"backward mark pagination stalled for {symbol} {interval} at {cursor_end}")
        rows.extend(new_rows)
        oldest_open = min(row_time(r) for r in new_rows)
        if oldest_open <= start_ms:
            break
        next_end = oldest_open - 1
        if next_end >= cursor_end:
            raise ApiError(f"non-advancing backward mark pagination for {symbol} {interval}")
        cursor_end = next_end
        time.sleep(0.12)
    dedup = {row_time(r): r for r in rows}
    return [dedup[k] for k in sorted(dedup) if k + step <= end_ms]

def write_csv_gz(path: Path, header: list[str], rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def quality(rows, step, start_ms=None, end_ms=None):
    times = sorted(int(r[0]) for r in rows)
    gaps = [((b - a) // step) - 1 for a, b in zip(times, times[1:]) if b - a > step]
    expected_bars = None
    range_covered = None
    if start_ms is not None and end_ms is not None:
        expected_bars = max(0, (end_ms - start_ms) // step)
        # A dataset only covers the requested interval when its first and
        # last closed candles span the full interval and there are no gaps.
        range_covered = bool(
            times and times[0] <= start_ms
            and times[-1] + step >= end_ms
            and not gaps
        )
    return {
        "rows": len(times),
        "expected_bars": expected_bars,
        "coverage_ratio": (len(times) / expected_bars) if expected_bars else None,
        "first_open_utc": datetime.fromtimestamp(times[0] / 1000, timezone.utc).isoformat() if times else None,
        "last_open_utc": datetime.fromtimestamp(times[-1] / 1000, timezone.utc).isoformat() if times else None,
        "duplicate_open_times": len(times) - len(set(times)),
        "gap_count": len(gaps),
        "missing_bars_estimate": sum(gaps),
        "continuous": not gaps and len(times) > 0,
        "range_covered": range_covered,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--symbols", default=",".join(UNIVERSE),
                        help="comma-separated base assets, e.g. BTC,SOL; BTC is included for regime features")
    parser.add_argument("--output", default="research-data/origin-highlander")
    parser.add_argument("--skip-mark", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.days <= 365:
        parser.error("--days must be between 1 and 365")
    bases = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    if not bases or len(set(bases)) != len(bases):
        parser.error("symbols must be non-empty and unique")
    now_ms = int(time.time() * 1000)
    end_ms = (now_ms // 60_000) * 60_000
    start_ms = end_ms - args.days * 86_400_000
    out = Path(args.output)
    available = contract_map()
    missing = [b for b in bases if b not in available]
    manifest = {
        "source": "Toobit public market-data REST API",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "requested_range": {"start_ms": start_ms, "end_ms_exclusive": end_ms, "days": args.days},
        "symbols_requested": bases, "symbols_missing": missing,
        "contracts": {}, "notes": [
            "Only fully closed candles are retained.",
            "No private endpoints, API keys, account data, or order operations are used.",
            "A missing contract or API schema mismatch is reported, never silently remapped.",
        ],
    }
    for base in bases:
        if base not in available:
            continue
        symbol = available[base]["symbol"]
        entry = {"contract_symbol": symbol, "intervals": {}}
        for interval in ("1m", "1h"):
            bars = fetch_klines(symbol, interval, start_ms, end_ms)
            if not bars:
                raise ApiError(f"no OHLCV data returned for {symbol} {interval}")
            write_csv_gz(out / base / f"{interval}.csv.gz", KLINE_COLUMNS, bars)
            entry["intervals"][interval] = quality(
                bars, INTERVAL_MS[interval], start_ms, end_ms
            )
            if not args.skip_mark:
                mark = fetch_mark_klines(symbol, interval, start_ms, end_ms)
                if mark:
                    mark_rows = [[r.get("time", r.get("t", r.get("curId"))),
                                  r.get("open"), r.get("high"), r.get("low"),
                                  r.get("close"), r.get("volume"), r.get("klineType")]
                                 for r in mark]
                    write_csv_gz(out / base / f"{interval}_mark.csv.gz",
                                 ["open_time", "open", "high", "low", "close", "volume", "interval"],
                                 mark_rows)
                    entry["intervals"][f"{interval}_mark"] = quality(
                        mark_rows, INTERVAL_MS[interval], start_ms, end_ms
                    )
                else:
                    entry["intervals"][f"{interval}_mark"] = {"rows": 0, "available": False}
        manifest["contracts"][base] = entry

    incomplete_datasets = []
    for base, contract in manifest["contracts"].items():
        for interval, stats in contract["intervals"].items():
            if stats.get("range_covered") is not True:
                incomplete_datasets.append({
                    "symbol": base,
                    "interval": interval,
                    "rows": stats.get("rows", 0),
                    "range_covered": stats.get("range_covered"),
                    "first_open_utc": stats.get("first_open_utc"),
                    "last_open_utc": stats.get("last_open_utc"),
                    "gap_count": stats.get("gap_count"),
                })
    manifest["incomplete_datasets"] = incomplete_datasets
    manifest["complete"] = (
        not missing
        and len(manifest["contracts"]) == len(bases)
        and not incomplete_datasets
    )
    out.mkdir(parents=True, exist_ok=True)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps(manifest, indent=2))
    if missing or not manifest["contracts"]:
        return 2
    if not manifest["complete"]:
        print(
            f"INCOMPLETE: {len(incomplete_datasets)} datasets failed full-range validation; "
            "refusing to report a successful collection.",
            file=sys.stderr,
        )
        return 3
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        raise
