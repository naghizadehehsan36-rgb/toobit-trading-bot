#!/usr/bin/env python3
"""Read-only historical OHLCV collector for the Origin/Highlander research branch."""
from __future__ import annotations

import csv
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

BASE_URL = os.getenv("TOOBIT_BASE_URL", "https://api.toobit.com")
SYMBOLS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "TRXUSDT", "LINKUSDT",
    "HBARUSDT", "XRPUSDT", "DOGEUSDT", "LTCUSDT", "ADAUSDT",
    "XLMUSDT", "UNIUSDT", "APTUSDT", "NEARUSDT",
]
INTERVALS = {"1h": 3_600_000, "4h": 14_400_000}
DAYS = int(os.getenv("LOOKBACK_DAYS", "120"))
LIMIT = 1000
OUT = Path("research_data/toobit")
OUT.mkdir(parents=True, exist_ok=True)
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "origin-highlander-research/1.0"})


def parse_rows(payload: Any) -> list[list[Any]]:
    if isinstance(payload, dict):
        for key in ("data", "rows", "result"):
            if key in payload and isinstance(payload[key], list):
                payload = payload[key]
                break
    if not isinstance(payload, list):
        raise ValueError(f"Unexpected kline response type: {type(payload).__name__}")
    rows = []
    for row in payload:
        if isinstance(row, dict):
            fields = [
                row.get("openTime", row.get("t")), row.get("open", row.get("o")),
                row.get("high", row.get("h")), row.get("low", row.get("l")),
                row.get("close", row.get("c")), row.get("volume", row.get("v")),
                row.get("closeTime", row.get("T")), row.get("quoteVolume", row.get("q")),
            ]
        elif isinstance(row, (list, tuple)) and len(row) >= 6:
            fields = list(row[:8])
            while len(fields) < 8:
                fields.append(None)
        else:
            continue
        if fields[0] is not None:
            rows.append(fields)
    return rows


def fetch_page(symbol: str, interval: str, start_ms: int, end_ms: int) -> list[list[Any]]:
    url = f"{BASE_URL}/quote/v1/klines"
    params = {"symbol": symbol, "interval": interval, "startTime": start_ms,
              "endTime": end_ms, "limit": LIMIT}
    last_error = None
    for attempt in range(6):
        try:
            response = SESSION.get(url, params=params, timeout=30)
            response.raise_for_status()
            return parse_rows(response.json())
        except Exception as exc:
            last_error = exc
            time.sleep(min(2 ** attempt, 30))
    raise RuntimeError(f"Request failed for {symbol} {interval}: {last_error}")


def collect(symbol: str, interval: str, start_ms: int, end_ms: int) -> dict[str, Any]:
    step = INTERVALS[interval]
    cursor = start_ms
    all_rows: dict[int, list[Any]] = {}
    pages = 0
    # Explicit bounded windows avoid silently truncating 1h history at Toobit's
    # 1,000-candle endpoint limit.
    while cursor <= end_ms:
        chunk_end = min(cursor + LIMIT * step, end_ms)
        rows = fetch_page(symbol, interval, cursor, chunk_end)
        pages += 1
        accepted = []
        for row in rows:
            try:
                ts = int(float(row[0]))
            except (TypeError, ValueError):
                continue
            if cursor <= ts <= chunk_end:
                all_rows[ts] = row
                accepted.append(ts)
        if accepted:
            # Re-request the last candle as an overlap. Toobit's startTime
            # boundary behaves exclusively in this endpoint; the overlap
            # prevents losing the first candle at a page boundary.
            newest = max(accepted)
            if newest + step >= end_ms:
                break
            if newest <= cursor:
                raise RuntimeError(f"Pagination stalled for {symbol} {interval} at {cursor}")
            cursor = newest
        else:
            cursor = chunk_end + step
        time.sleep(0.12)

    ordered = [all_rows[k] for k in sorted(all_rows)]
    path = OUT / f"{symbol}_{interval}.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["open_time_ms", "open", "high", "low", "close", "volume", "close_time_ms", "quote_volume"])
        writer.writerows(ordered)

    gaps = []
    timestamps = sorted(all_rows)
    for left, right in zip(timestamps, timestamps[1:]):
        if right - left > step:
            gaps.append({"after_ms": left, "before_ms": right, "missing_bars": (right-left)//step-1})
    return {
        "symbol": symbol, "interval": interval, "rows": len(ordered),
        "pages": pages, "first_open_time_ms": timestamps[0] if timestamps else None,
        "last_open_time_ms": timestamps[-1] if timestamps else None,
        "gap_count": len(gaps), "gaps": gaps[:100], "file": str(path),
    }


def main() -> int:
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=DAYS)
    start_ms = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    results, failures = [], []
    for symbol in SYMBOLS:
        for interval in INTERVALS:
            try:
                item = collect(symbol, interval, start_ms, end_ms)
                results.append(item)
                print(json.dumps(item, ensure_ascii=False))
            except Exception as exc:
                failures.append({"symbol": symbol, "interval": interval, "error": str(exc)})
                print(f"ERROR {symbol} {interval}: {exc}", file=sys.stderr)

    manifest = {
        "source": "Toobit public /quote/v1/klines", "base_url": BASE_URL,
        "retrieved_at_utc": datetime.now(timezone.utc).isoformat(),
        "requested_lookback_days": DAYS, "requested_start_ms": start_ms,
        "requested_end_ms": end_ms, "symbols": SYMBOLS,
        "intervals": list(INTERVALS), "results": results, "failures": failures,
        "complete": not failures and len(results) == len(SYMBOLS) * len(INTERVALS),
    }
    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps({"complete": manifest["complete"], "datasets": len(results), "failures": len(failures)}))
    return 0 if manifest["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
