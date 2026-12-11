#!/usr/bin/env python3
"""Research-only PB14-S backtest: Binance positioning signals, Toobit BTC 5m fills.

No account credentials, private endpoints, or order placement are used.
"""
from __future__ import annotations
import bisect, csv, io, json, math, os, statistics, sys, time, zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

START = datetime(2024, 4, 1, tzinfo=timezone.utc)
END = datetime(2026, 4, 4, tzinfo=timezone.utc)
SYMBOL = "BTC-SWAP-USDT"
BINANCE_SYMBOL = "BTCUSDT"
INTERVAL_MS = 5 * 60 * 1000
FEE = 0.0005
SLIPPAGE = 0.00045
INITIAL_EQUITY = 1000.0
OUT = "pb14_s_report.json"

def get(url, timeout=35):
    req = Request(url, headers={"User-Agent": "PB14S-research/1.0"})
    with urlopen(req, timeout=timeout) as r:
        return r.read()

def fetch_metrics_day(day):
    stamp = day.strftime("%Y-%m-%d")
    url = f"https://data.binance.vision/data/futures/um/daily/metrics/{BINANCE_SYMBOL}/{BINANCE_SYMBOL}-metrics-{stamp}.zip"
    try:
        raw = get(url)
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            names = [n for n in z.namelist() if n.endswith(".csv")]
            if not names:
                return []
            rows = csv.DictReader(io.TextIOWrapper(z.open(names[0]), encoding="utf-8"))
            out = []
            for r in rows:
                try:
                    t = datetime.strptime(r["create_time"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                    top = float(r["count_toptrader_long_short_ratio"])
                    retail = float(r["count_long_short_ratio"])
                    if math.isfinite(top) and math.isfinite(retail) and top > 0 and retail > 0:
                        out.append((int(t.timestamp() * 1000), top/(1+top), retail/(1+retail)))
                except (KeyError, ValueError, TypeError):
                    continue
            return out
    except HTTPError as e:
        if e.code == 404:
            return []
        raise

def download_metrics():
    days = []
    d = START.date()
    while d <= END.date():
        days.append(datetime(d.year, d.month, d.day, tzinfo=timezone.utc))
        d += timedelta(days=1)
    data = []
    missing = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(fetch_metrics_day, day): day for day in days}
        for f in as_completed(futures):
            rows = f.result()
            if rows:
                data.extend(rows)
            else:
                missing += 1
    data.sort(key=lambda x: x[0])
    dedup = {}
    for row in data:
        dedup[row[0]] = row[1:]
    return [(t, *v) for t, v in sorted(dedup.items())], missing

def fetch_toobit_chunk(start_ms, end_ms):
    # The documented USDT-M historical endpoint is markPrice/klines;
    # /quote/v1/klines returned an empty array for the contract symbol.
    params = urlencode({"symbol": SYMBOL, "interval": "5m", "limit": 2000,
                        "from": start_ms, "to": end_ms})
    raw = get("https://api.toobit.com/quote/v1/markPrice/klines?" + params)
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict) or payload.get("code") != 200 or not isinstance(payload.get("data"), list):
        raise RuntimeError(f"Toobit mark-price kline API error: {payload}")
    out = []
    for row in payload["data"]:
        if isinstance(row, dict):
            try:
                t = int(row["time"])
                o,h,l,c = (float(row[k]) for k in ("open","high","low","close"))
                if t > 0 and min(o,h,l,c) > 0 and h >= max(o,l,c) and l <= min(o,h,c):
                    out.append((t,o,h,l,c))
            except (KeyError, ValueError, TypeError):
                continue
    return out

def download_toobit():
    start_ms = int(START.timestamp()*1000)
    end_ms = int(END.timestamp()*1000)
    chunk_ms = 2000 * INTERVAL_MS
    all_rows = {}
    cursor = start_ms
    calls = 0
    while cursor < end_ms:
        stop = min(cursor + chunk_ms - 1, end_ms)
        rows = fetch_toobit_chunk(cursor, stop)
        calls += 1
        for r in rows:
            if start_ms <= r[0] < end_ms:
                all_rows[r[0]] = r[1:]
        # Advance by the requested window, not the last returned candle,
        # so missing periods and pre-listing history cannot cause a loop.
        cursor = stop + 1
        if calls % 20 == 0:
            print(f"Toobit chunks: {calls}; candles collected: {len(all_rows)}", flush=True)
        time.sleep(0.08)
    return [(t,*v) for t,v in sorted(all_rows.items())], calls

def max_drawdown(equity_curve):
    peak = -float("inf"); worst = 0.0
    for x in equity_curve:
        peak = max(peak, x)
        if peak > 0:
            worst = min(worst, x/peak - 1.0)
    return worst

def main():
    print("Downloading Binance 5m metrics archive...", flush=True)
    metrics, missing_days = download_metrics()
    print(f"Binance metrics rows={len(metrics)}, missing_days={missing_days}", flush=True)
    print("Downloading Toobit BTC-SWAP-USDT 5m candles...", flush=True)
    prices, chunks = download_toobit()
    print(f"Toobit candles={len(prices)}, chunks={chunks}", flush=True)
    if not metrics or not prices:
        raise RuntimeError("Insufficient source data: Binance metrics or Toobit candles are empty.")

    # Align exact 5m timestamps. Binance daily metrics timestamps are the
    # exchange snapshot labels; only exact timestamp matches are admitted.
    m = {r[0]: (r[1],r[2]) for r in metrics}
    rows = []
    for t,o,h,l,c in prices:
        if t in m and START.timestamp()*1000 <= t < END.timestamp()*1000:
            top, retail = m[t]
            rows.append({"t":t,"o":o,"h":h,"l":l,"c":c,"top":top,"ret":retail,
                         "avg":(top+retail)/2})
    rows.sort(key=lambda x:x["t"])
    if len(rows) < 288*30:
        raise RuntimeError(f"Only {len(rows)} aligned bars; need at least 30 days of exact overlap.")
    # De-duplicate timestamps defensively.
    unique = {r["t"]:r for r in rows}
    rows = [unique[t] for t in sorted(unique)]
    # Compute 24h positioning velocity using exact timestamps (not row offsets),
    # and 12h price range from all Toobit candles, including bars with missing metrics.
    price_by_t = {x[0]: x[1:] for x in prices}
    price_times = sorted(price_by_t)
    for r in rows:
        prev = m.get(r["t"] - 24*60*60*1000)
        if prev:
            r["top_vel_pp"] = (r["top"] - prev[0])*100
            r["ret_vel_pp"] = (r["ret"] - prev[1])*100
        else:
            r["top_vel_pp"] = None; r["ret_vel_pp"] = None
        left = bisect.bisect_right(price_times, r["t"]-12*60*60*1000)
        right = bisect.bisect_right(price_times, r["t"])
        window = [price_by_t[t] for t in price_times[left:right]]
        if len(window) >= 120:
            r["range12_pct"] = (max(v[1] for v in window)/min(v[2] for v in window)-1)*100
        else:
            r["range12_pct"] = None

    trades=[]; pos=None; signal_count=0; equity=INITIAL_EQUITY; curve=[equity]; was_eligible=False
    for i,r in enumerate(rows):
        eligible = (r["top_vel_pp"] is not None and r["range12_pct"] is not None
                    and 0.56 <= r["avg"] <= 0.68 and r["top_vel_pp"] < -1.0
                    and r["ret_vel_pp"] > 1.0 and r["range12_pct"] < 2.5)
        new_signal = eligible and not was_eligible
        was_eligible = eligible
        if pos is not None:
            held = i-pos["entry_i"]
            # Protective stop and trailing stop are evaluated on candle extremes.
            stop_hit = r["h"] >= pos["hard_stop"]
            trail_hit = pos["trail"] is not None and r["h"] >= pos["trail"]
            if stop_hit or trail_hit:
                # Conservative stop-first execution if both levels are crossed.
                raw_exit = pos["hard_stop"] if stop_hit else pos["trail"]
                reason = "hard_stop_5pct" if stop_hit else "trailing_stop_5pct"
            elif abs(r["avg"]-pos["entry_avg"]) >= 0.13:
                raw_exit = r["c"]; reason = "fuel_shift_13pp"
            elif held >= 14*24*12:
                raw_exit = r["c"]; reason = "max_hold_14d"
            else:
                raw_exit = None; reason = None
            if raw_exit is not None:
                exit_px = raw_exit*(1+SLIPPAGE)
                gross = (pos["entry_px"]-exit_px)/pos["entry_px"]
                net = gross - 2*FEE
                pnl = equity*net
                equity += pnl
                trades.append({
                    "entry_time":datetime.fromtimestamp(pos["entry_t"]/1000,timezone.utc).isoformat(),
                    "exit_time":datetime.fromtimestamp(r["t"]/1000,timezone.utc).isoformat(),
                    "entry_price":round(pos["entry_px"],4),"exit_price":round(exit_px,4),
                    "gross_return_pct":round(gross*100,5),"net_return_pct":round(net*100,5),
                    "pnl_usdt":round(pnl,4),"reason":reason,"bars_held":held
                })
                pos=None
                curve.append(equity)
                continue
            # For shorts, track the lowest low since entry; trail activates after >2% favorable move.
            pos["lowest"] = min(pos["lowest"], r["l"])
            favorable = pos["entry_px"]/pos["lowest"] - 1
            if favorable > 0.02:
                candidate = pos["lowest"]*(1+0.05)
                pos["trail"] = candidate if pos["trail"] is None else min(pos["trail"],candidate)
            continue

        if new_signal:
            signal_count += 1
            # Enter at next candle open to avoid same-bar look-ahead.
            if i+1 < len(rows):
                nxt=rows[i+1]
                entry_px=nxt["o"]*(1-SLIPPAGE)
                pos={"entry_i":i+1,"entry_t":nxt["t"],"entry_px":entry_px,
                     "entry_avg":r["avg"],"hard_stop":entry_px*1.05,
                     "lowest":entry_px,"trail":None}
    if pos is not None:
        r=rows[-1]; exit_px=r["c"]*(1+SLIPPAGE)
        gross=(pos["entry_px"]-exit_px)/pos["entry_px"]; net=gross-2*FEE
        pnl=equity*net; equity+=pnl
        trades.append({"entry_time":datetime.fromtimestamp(pos["entry_t"]/1000,timezone.utc).isoformat(),
                       "exit_time":datetime.fromtimestamp(r["t"]/1000,timezone.utc).isoformat(),
                       "entry_price":round(pos["entry_px"],4),"exit_price":round(exit_px,4),
                       "gross_return_pct":round(gross*100,5),"net_return_pct":round(net*100,5),
                       "pnl_usdt":round(pnl,4),"reason":"end_of_data","bars_held":len(rows)-1-pos["entry_i"]})
        curve.append(equity)

    wins=[x for x in trades if x["pnl_usdt"]>0]
    losses=[x for x in trades if x["pnl_usdt"]<0]
    gross_profit=sum(x["pnl_usdt"] for x in wins)
    gross_loss=abs(sum(x["pnl_usdt"] for x in losses))
    pf=(gross_profit/gross_loss) if gross_loss else (None if not wins else "infinite")
    split=int(len(rows)*0.70)
    split_time=rows[split]["t"]
    oos=[x for x in trades if int(datetime.fromisoformat(x["entry_time"]).timestamp()*1000)>=split_time]
    oos_w=[x for x in oos if x["pnl_usdt"]>0]; oos_l=[x for x in oos if x["pnl_usdt"]<0]
    oos_gp=sum(x["pnl_usdt"] for x in oos_w); oos_gl=abs(sum(x["pnl_usdt"] for x in oos_l))
    report={
      "strategy":"PB14-S V3b (reported rules; independent implementation)",
      "source":"https://github.com/MG-Trading-Terminal/trading-strategy/blob/main/strategies/positioning-based-btc.md",
      "signal_source":"Binance USD-M daily metrics archive, 5m",
      "execution_source":"Toobit BTC-SWAP-USDT 5m Mark Price OHLC (public historical endpoint)",
      "requested_period":{"start":START.isoformat(),"end":END.isoformat()},
      "actual_overlap":{"start":datetime.fromtimestamp(rows[0]["t"]/1000,timezone.utc).isoformat(),
                        "end":datetime.fromtimestamp(rows[-1]["t"]/1000,timezone.utc).isoformat(),
                        "aligned_bars":len(rows),"toobit_candles":len(prices),
                        "binance_metrics_rows":len(metrics),"missing_binance_metric_days":missing_days,
                        "toobit_api_chunks":chunks},
      "rules":{"zone_avg_long_pct":[56,68],"top_long_velocity_24h_pp_below":-1,
               "retail_long_velocity_24h_pp_above":1,"range_12h_pct_below":2.5,
               "entry":"next Toobit 5m candle open","exit_fuel_shift_pp":13,
               "hard_stop_pct":5,"trailing_stop_pct":5,"trailing_activation_profit_pct":2,
               "max_hold_days":14,"position":"short only","one_position_at_a_time":True},
      "costs":{"taker_fee_each_side_pct":FEE*100,"slippage_each_side_pct":SLIPPAGE*100,
               "funding":"excluded; Toobit historical funding series not fetched"},
      "results":{"signals":signal_count,"trades":len(trades),"wins":len(wins),"losses":len(losses),
                 "win_rate_pct":round(100*len(wins)/len(trades),2) if trades else None,
                 "profit_factor":round(pf,4) if isinstance(pf,float) else pf,
                 "gross_profit_usdt":round(gross_profit,4),"gross_loss_usdt":round(gross_loss,4),
                 "net_profit_usdt":round(equity-INITIAL_EQUITY,4),
                 "return_pct":round((equity/INITIAL_EQUITY-1)*100,4),
                 "max_drawdown_pct":round(max_drawdown(curve)*100,4),
                 "initial_equity_usdt":INITIAL_EQUITY,"final_equity_usdt":round(equity,4),
                 "oos_trades":len(oos),"oos_win_rate_pct":round(100*len(oos_w)/len(oos),2) if oos else None,
                 "oos_profit_factor":round(oos_gp/oos_gl,4) if oos_gl else (None if not oos_w else "infinite")},
      "limitations":["Signals use Binance BTCUSDT positioning while fills use Toobit BTC-SWAP-USDT: cross-exchange basis and participant populations differ.",
                     "Toobit public futures historical endpoint supplies Mark Price OHLC, not traded-contract OHLC; fills are approximated from Mark Price with slippage. Stop-first if both hard/trailing levels touched in one candle.",
                     "Funding is excluded; reported PF 3.25 is a source claim, not an expected outcome.",
                     "The source report does not publish executable code or trade-by-trade PB14-S ledger; this is an independent reconstruction.",
                     "Source document contains an internal count/PF inconsistency: 78 trades are attributed to PF 1.48 before a final V3b PF 3.25 claim."],
      "trades":trades
    }
    with open(OUT,"w",encoding="utf-8") as f: json.dump(report,f,ensure_ascii=False,indent=2)
    print(json.dumps({k:v for k,v in report.items() if k!="trades"},ensure_ascii=False,indent=2))
    if not trades:
        print("No completed trades; PF is undefined.",flush=True)
    print(f"REPORT_FILE={OUT}",flush=True)

if __name__=="__main__":
    main()
