#!/usr/bin/env python3
"""Read-only Toobit historical market-data collector for isolated research.

This script never imports the trading bot, reads no credentials, and cannot place orders.
"""
from __future__ import annotations

import argparse
import csv
import json
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = "https://api.toobit.com"
KLINE_PATH = "/quote/v1/klines"
FUNDING_PATH = "/api/v1/futures/historyFundingRate"
INTERVAL_MS = 60 * 60 * 1000


def ms(value: str, *, end: bool = False) -> int:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    if end:
        dt = dt.replace(hour=23, minute=59, second=59, microsecond=999000)
    return int(dt.timestamp() * 1000)


def get_json(path: str, params: dict) -> object:
    url = BASE + path + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "toobit-research-data-collector/1.0"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception:
            if attempt == 4:
                raise
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("unreachable")


def fetch_klines(symbol: str, start_ms: int, end_ms: int) -> list[list]:
    """Page backward from the newest completed bar; Toobit caps each response at 1,000."""
    rows: dict[int, list] = {}
    page_end = end_ms
    while page_end >= start_ms:
        payload = get_json(KLINE_PATH, {
            "symbol": symbol, "interval": "1h",
            "startTime": start_ms, "endTime": page_end, "limit": 1000,
        })
        if not isinstance(payload, list):
            raise RuntimeError(f"Unexpected kline response: {str(payload)[:500]}")
        batch = [r for r in payload if isinstance(r, list) and len(r) >= 6]
        if not batch:
            break
        for row in batch:
            rows[int(row[0])] = row
        oldest = min(int(r[0]) for r in batch)
        if oldest <= start_ms or len(batch) < 1000:
            break
        next_end = oldest - 1
        if next_end >= page_end:
            raise RuntimeError(f"Kline backward pagination did not advance: page_end={page_end}, oldest={oldest}")
        page_end = next_end
        time.sleep(0.12)
    return [rows[k] for k in sorted(rows) if start_ms <= k <= end_ms]


def fetch_funding(symbol: str, max_pages: int = 1) -> tuple[list[dict], str]:
    """Fetch the latest 1,000 Toobit funding settlements.

    Toobit's public endpoint returned a bounded recent page; ID-based historical
    pagination did not advance reliably in the live test. Keep the bounded page
    and expose its exact coverage rather than fabricating historical funding.
    """
    payload = get_json(FUNDING_PATH, {"symbol": symbol, "limit": 1000})
    if not isinstance(payload, list):
        raise RuntimeError(f"Unexpected funding response: {str(payload)[:500]}")
    rows = [x for x in payload if isinstance(x, dict) and x.get("id") is not None]
    rows.sort(key=lambda x: int(x.get("settleTime", 0)))
    status = "latest_page_only" if len(rows) >= 1000 else "available_records_exhausted"
    return rows, status


def write_csv(path: Path, headers: list[str], rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=headers)
        writer.writeheader()
        writer.writerows(rows)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--symbol", default="BTC-SWAP-USDT")
    parser.add_argument("--start", default="2020-01-01")
    parser.add_argument("--end", default=datetime.now(timezone.utc).date().isoformat())
    parser.add_argument("--out", default="research-data")
    args = parser.parse_args()

    start_ms, end_ms = ms(args.start), ms(args.end, end=True)
    if end_ms <= start_ms:
        raise SystemExit("--end must be later than --start")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    candles = fetch_klines(args.symbol, start_ms, end_ms)
    if not candles:
        raise SystemExit("Toobit returned no hourly candles for the requested interval.")

    candle_rows = [{
        "open_time_ms": int(r[0]), "open": r[1], "high": r[2], "low": r[3],
        "close": r[4], "volume": r[5],
        "quote_volume": r[7] if len(r) > 7 else "",
        "trade_count": r[8] if len(r) > 8 else "",
        "taker_buy_base_volume": r[9] if len(r) > 9 else "",
        "taker_buy_quote_volume": r[10] if len(r) > 10 else "",
    } for r in candles]
    write_csv(out / "toobit_1h_klines.csv", list(candle_rows[0]), candle_rows)

    funding, funding_status = fetch_funding(args.symbol)
    funding_rows = [{
        "id": x.get("id", ""), "symbol": x.get("symbol", ""),
        "settle_time_ms": x.get("settleTime", ""),
        "settle_rate": x.get("settleRate", ""), "period": x.get("period", ""),
    } for x in funding]
    if funding_rows:
        write_csv(out / "toobit_funding_history.csv", list(funding_rows[0]), funding_rows)

    times = [int(r[0]) for r in candles]
    gaps = sum(1 for a, b in zip(times, times[1:]) if b - a != INTERVAL_MS)
    manifest = {
        "source": "Toobit public USDT-M Futures market data",
        "symbol": args.symbol, "interval": "1h",
        "requested_start_utc": args.start, "requested_end_utc": args.end,
        "first_candle_utc": datetime.fromtimestamp(times[0] / 1000, timezone.utc).isoformat(),
        "last_candle_utc": datetime.fromtimestamp(times[-1] / 1000, timezone.utc).isoformat(),
        "candle_count": len(candles), "hourly_gaps": gaps,
        "funding_records": len(funding_rows), "funding_pagination_status": funding_status,
        "funding_first_settle_utc": datetime.fromtimestamp(int(funding_rows[0]["settle_time_ms"]) / 1000, timezone.utc).isoformat() if funding_rows else None,
        "funding_last_settle_utc": datetime.fromtimestamp(int(funding_rows[-1]["settle_time_ms"]) / 1000, timezone.utc).isoformat() if funding_rows else None,
        "warnings": [
            "Historical candles and funding are collected for a separate, code-faithful research backtest.",
            "Funding coverage must be checked against the requested candle interval before net-PnL claims.",
            "Toobit public market data only; no API keys, account access, or order endpoints are used.",
        ],
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
