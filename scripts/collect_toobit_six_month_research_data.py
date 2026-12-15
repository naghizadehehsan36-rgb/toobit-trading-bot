#!/usr/bin/env python3
"""Download a reproducible six-month Toobit BTC 1h + funding dataset.

Public, read-only endpoints only. No account credentials and no order methods.
The collector fails closed if either series does not cover the requested window.
"""
from __future__ import annotations

import argparse
import csv
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BASE = "https://api.toobit.com"
SYMBOL = "BTC-SWAP-USDT"
HOUR_MS = 3_600_000


def get_json(path: str, params: dict) -> object:
    url = f"{BASE}{path}?{urlencode(params)}"
    req = Request(url, headers={"User-Agent": "toobit-research-data-collector/1.0"})
    for attempt in range(5):
        try:
            with urlopen(req, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except (HTTPError, URLError, TimeoutError) as exc:
            if attempt == 4:
                raise RuntimeError(f"Toobit request failed: {path}: {exc}") from exc
            time.sleep(1.5 * (attempt + 1))
    raise AssertionError("unreachable")


def collect_klines(start_ms: int, end_ms: int) -> list[list]:
    # Toobit caps a response at 1000 rows and may return only the newest
    # rows in a broad time range. Query bounded, non-overlapping windows
    # below that cap instead of relying on a moving startTime cursor.
    rows: dict[int, list] = {}
    window_ms = 900 * HOUR_MS
    cursor = start_ms
    while cursor < end_ms:
        window_end = min(cursor + window_ms, end_ms)
        page = get_json("/quote/v1/klines", {
            "symbol": SYMBOL, "interval": "1h", "startTime": cursor,
            "endTime": window_end, "limit": 1000,
        })
        if not isinstance(page, list):
            raise RuntimeError(f"Unexpected kline response type: {type(page).__name__}")
        parsed = sorted((row for row in page if isinstance(row, list) and len(row) >= 6),
                        key=lambda row: int(row[0]))
        for row in parsed:
            ts = int(row[0])
            if cursor <= ts < window_end:
                rows[ts] = row
        # A bounded window is intentionally smaller than the API's 1000-row
        # cap. An empty/short response is retained for the final coverage
        # validation rather than silently advancing with fabricated candles.
        if len(parsed) > 1000:
            raise RuntimeError(f"Toobit returned more than 1000 candles for one window: {len(parsed)}")
        cursor = window_end
        time.sleep(0.15)
    return [rows[k] for k in sorted(rows)]


def collect_funding(start_ms: int, end_ms: int) -> list[dict]:
    by_id: dict[str, dict] = {}
    end_id = None
    for _ in range(30):
        params = {"symbol": SYMBOL, "limit": 1000}
        if end_id is not None:
            params["endId"] = end_id
        page = get_json("/api/v1/futures/historyFundingRate", params)
        if not isinstance(page, list):
            raise RuntimeError(f"Unexpected funding response type: {type(page).__name__}")
        valid = [r for r in page if isinstance(r, dict) and
                 {"id", "symbol", "settleTime", "settleRate"}.issubset(r)]
        if not valid:
            break
        for row in valid:
            if row["symbol"] == SYMBOL:
                by_id[str(row["id"])] = row
        oldest = min(valid, key=lambda r: int(r["settleTime"]))
        if int(oldest["settleTime"]) <= start_ms:
            break
        ids = [int(r["id"]) for r in valid]
        next_end_id = str(min(ids))
        if end_id == next_end_id:
            raise RuntimeError("Funding pagination cursor did not advance")
        end_id = next_end_id
        time.sleep(0.15)
    else:
        raise RuntimeError("Funding pagination exceeded 30 pages; refusing partial data")
    result = [r for r in by_id.values()
              if start_ms <= int(r["settleTime"]) < end_ms]
    result.sort(key=lambda r: int(r["settleTime"]))
    return result


def write_csv(path: Path, header: list[str], rows: list[list]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(rows)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=183)
    parser.add_argument("--output", default="research-data")
    args = parser.parse_args()
    if not 180 <= args.days <= 730:
        raise SystemExit("--days must be between 180 and 730")
    end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(days=args.days)
    start_ms, end_ms = int(start.timestamp() * 1000), int(end.timestamp() * 1000)
    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)

    klines = collect_klines(start_ms, end_ms)
    funding = collect_funding(start_ms, end_ms)
    expected_hours = args.days * 24
    first_k = int(klines[0][0]) if klines else None
    last_k = int(klines[-1][0]) if klines else None
    first_f = int(funding[0]["settleTime"]) if funding else None
    last_f = int(funding[-1]["settleTime"]) if funding else None
    if len(klines) < expected_hours - 3 or first_k is None or first_k > start_ms + HOUR_MS:
        raise RuntimeError(f"Incomplete 1h candles: {len(klines)} rows; expected about {expected_hours}")
    if first_f is None or first_f > start_ms + 8 * HOUR_MS:
        raise RuntimeError("Funding history does not cover the beginning of the requested window")
    if last_f is None or last_f < end_ms - 24 * HOUR_MS:
        raise RuntimeError("Funding history does not reach close to the end of the requested window")

    write_csv(out / "toobit_btc_1h.csv",
              ["open_time_ms", "open", "high", "low", "close", "volume"],
              [[int(r[0]), *r[1:6]] for r in klines])
    write_csv(out / "toobit_btc_funding.csv",
              ["id", "symbol", "settle_time_ms", "settle_rate", "period"],
              [[r["id"], r["symbol"], int(r["settleTime"]),
                r["settleRate"], r.get("period", "")] for r in funding])
    manifest = {
        "source": "Toobit public USDT-M futures API",
        "symbol": SYMBOL,
        "requested_days": args.days,
        "requested_start_utc": start.isoformat(),
        "requested_end_utc": end.isoformat(),
        "kline_interval": "1h",
        "kline_rows": len(klines),
        "kline_first_utc": datetime.fromtimestamp(first_k / 1000, timezone.utc).isoformat(),
        "kline_last_utc": datetime.fromtimestamp(last_k / 1000, timezone.utc).isoformat(),
        "funding_rows": len(funding),
        "funding_first_utc": datetime.fromtimestamp(first_f / 1000, timezone.utc).isoformat(),
        "funding_last_utc": datetime.fromtimestamp(last_f / 1000, timezone.utc).isoformat(),
        "coverage_validated": True,
        "note": "No synthetic candles or funding rates; gaps are retained as gaps."
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
