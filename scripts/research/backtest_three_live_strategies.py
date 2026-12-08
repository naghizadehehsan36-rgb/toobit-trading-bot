#!/usr/bin/env python3
"""Historical signal replay of the exact current Toobit live strategy signal engines.

This is a read-only signal/entry-condition audit, not a fill-accurate PnL simulator.
"""
from __future__ import annotations
import argparse,csv,json,sys
from datetime import datetime,timezone
from pathlib import Path
from collections import Counter\nfrom decimal import Decimal

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/"src"))
from toobit.supertrend_bollinger import pair_12h_into_daily,indicator_series
from toobit.ensemble_trend_following import _signal as donchian_signal
from toobit.b_balanced_3x import BBalancedRunner,MarketBar,SOURCE_CONFIG

UNIVERSE=("BTC","DOGE","ETH","HYPE","LINK","SOL","SUI","VVV","XPL","XRP","ZEC")
HOUR_MS=3_600_000
TWELVE_HOURS_MS=12*HOUR_MS

def load_rows(path):
    with path.open(newline="",encoding="utf-8") as f:return list(csv.DictReader(f))

def read_12h(path):
    rows=load_rows(path)
    if not rows:raise ValueError(f"no 12h history: {path.name}")
    out=[]
    for r in rows:
        t=int(r["open_time_ms"])
        out.append([t,r["open"],r["high"],r["low"],r["close"],r["volume"],r.get("close_time_ms",""),r["quote_volume"]])
    return out

def read_hourly(path):
    rows=load_rows(path)
    bars=[]
    for r in rows:
        ts=datetime.fromtimestamp(int(r["open_time_ms"])/1000,timezone.utc)
        vals=[float(r[k]) for k in ("open","high","low","close","volume")]
        if any(v<=0 for v in vals[:4]):raise ValueError("non-positive BTC hourly OHLC")
        bars.append(MarketBar(ts,*vals))
    if len(bars)<250:raise ValueError(f"only {len(bars)} BTC 1h bars; 250 required for live warm-up")
    for a,b in zip(bars,bars[1:]):
        if int((b.timestamp-a.timestamp).total_seconds()*1000)!=HOUR_MS:raise ValueError("BTC 1h history has a gap")
    return bars

def read_funding(path):
    if not path.exists():return {},{"coverage":"unavailable","records":0}
    rows=load_rows(path);out={}
    for r in rows:
        try:out[int(r["settle_time_ms"])]=float(r["settle_rate"])
        except (ValueError,TypeError,KeyError):continue
    return out,{"coverage":"latest_page_only_or_exhausted","records":len(out)}

def daily_segments_for_coin(root,coin):
    raw=read_12h(root/f"toobit_12h_{coin}.csv")
    valid=[];rejected=[]
    for row in raw:
        opened=int(row[0])
        try:
            op,hi,lo,cl=(Decimal(str(row[i])) for i in (1,2,3,4))
            if not all(x.is_finite() and x>0 for x in (op,hi,lo,cl)):
                raise ValueError("non-finite or non-positive OHLC")
            if hi < max(op,cl,lo) or lo > min(op,cl,hi):
                raise ValueError(f"inconsistent OHLC open={op}, high={hi}, low={lo}, close={cl}")
            valid.append(row)
        except Exception as exc:
            rejected.append({"open_time_ms":opened,"reason":str(exc)})
    # Never silently bridge a missing or invalid 12h candle. Each continuous
    # source segment is paired and replayed independently with fresh warm-up.
    raw_segments=[];current=[]
    for row in valid:
        if current and int(row[0])-int(current[-1][0])!=TWELVE_HOURS_MS:
            raw_segments.append(current);current=[]
        current.append(row)
    if current:raw_segments.append(current)
    daily_segments=[];skipped=[]
    for index,segment in enumerate(raw_segments):
        try:
            last_open=max(int(r[0]) for r in segment)
            bars=pair_12h_into_daily(segment,server_time_ms=last_open+TWELVE_HOURS_MS+1)
            daily_segments.append(bars)
        except Exception as exc:
            skipped.append({"segment":index,"raw_12h_bars":len(segment),"reason":f"{type(exc).__name__}: {exc}"})
    if not daily_segments:
        raise ValueError(f"{coin}: no continuous valid daily segment; rejected_12h_candles={len(rejected)}, skipped_segments={skipped}")
    return daily_segments,{"rejected_12h_candles":rejected,"skipped_segments":skipped,
        "valid_daily_segments":[len(x) for x in daily_segments],"valid_daily_bars":sum(len(x) for x in daily_segments)}
def audit_st_bb(root):
    per_symbol={};total_signal_days=0;total_entries=0;total_exits=0
    for coin in UNIVERSE:
        segments,quality=daily_segments_for_coin(root,coin)
        signal_days=entries=exits=0;last_values={}
        for bars in segments:
            signals=[]
            for i in range(len(bars)):
                if i<29:
                    signals.append(False);continue
                window=bars[max(0,i-499):i+1]
                signals.append(bool(indicator_series(window)["long_signal"][-1]))
            entries+=sum(1 for i,x in enumerate(signals) if x and (i==0 or not signals[i-1]))
            exits+=sum(1 for i,x in enumerate(signals) if not x and i>0 and signals[i-1])
            signal_days+=sum(bool(x) for x in signals)
            last_values={"last_signal":bool(signals[-1]),"last_supertrend_direction":indicator_series(bars[-500:])["supertrend_direction"][-1],
                "last_bollinger_middle":indicator_series(bars[-500:])["bollinger_middle"][-1],
                "last_true_range_ratio":indicator_series(bars[-500:])["volatility_ratio"][-1]}
        per_symbol[coin]={"daily_bars":quality["valid_daily_bars"],"valid_segments":quality["valid_daily_segments"],
            "signal_days":signal_days,"entry_transitions":entries,"exit_transitions":exits,**last_values,"data_quality":quality}
        total_signal_days+=signal_days;total_entries+=entries;total_exits+=exits
    return {"strategy":"ST_BB / supertrend_bollinger","universe":per_symbol,
        "totals":{"signal_days":total_signal_days,"entry_transitions":total_entries,"exit_transitions":total_exits},
        "validation":"production indicator_series() reused on rolling 500-daily-bar windows; invalid source candles are reported and split the replay into separate warm-up segments"}
def audit_donchian(root):
    per_symbol={};total_active=0;total_entries=0;total_exits=0
    for coin in UNIVERSE:
        segments,quality=daily_segments_for_coin(root,coin)
        active=entries=exits=0;last_values={}
        for bars in segments:
            sides=[];scores=[]
            for i in range(len(bars)):
                if i<100:
                    sides.append(0);scores.append(0);continue
                window=bars[max(0,i-499):i+1]
                side,atr,score=donchian_signal(window)
                sides.append(side);scores.append(score)
            active+=sum(1 for x in sides if x)
            entries+=sum(1 for i,x in enumerate(sides) if x and (i==0 or not sides[i-1]))
            exits+=sum(1 for i,x in enumerate(sides) if not x and i>0 and sides[i-1])
            if len(bars)>=101:
                final=donchian_signal(bars[-500:])
                if (sides[-1],scores[-1])!=(final[0],final[2]):raise AssertionError(f"{coin}: Donchian replay differs from production _signal")
                last_values={"last_side":("LONG" if sides[-1]>0 else "SHORT" if sides[-1]<0 else None),
                    "last_vote_score":scores[-1],"last_atr_pct":str(final[1]) if final[1] is not None else None}
        per_symbol[coin]={"daily_bars":quality["valid_daily_bars"],"valid_segments":quality["valid_daily_segments"],
            "active_signal_days":active,"entry_transitions":entries,"exit_transitions":exits,**last_values,"data_quality":quality}
        total_active+=active;total_entries+=entries;total_exits+=exits
    return {"strategy":"DONCHIAN / ensemble_trend_following","universe":per_symbol,
        "totals":{"active_signal_days":total_active,"entry_transitions":total_entries,"exit_transitions":total_exits},
        "validation":"production _signal() reused for every historical daily prefix on rolling 500-day windows; invalid source candles are reported and split into separate warm-up segments"}

