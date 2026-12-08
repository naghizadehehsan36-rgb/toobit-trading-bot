#!/usr/bin/env python3
"""Historical signal replay of the exact current Toobit live strategy signal engines.

This is a read-only signal/entry-condition audit, not a fill-accurate PnL simulator.
"""
from __future__ import annotations
import argparse,csv,json,sys
from datetime import datetime,timezone
from pathlib import Path
from collections import Counter
from decimal import Decimal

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


def audit_b_balanced(root):
    bars=read_hourly(root/"toobit_1h_BTC.csv")
    funding,funding_meta=read_funding(root/"toobit_funding_BTC.csv")

    def replay(start_index):
        runner=BBalancedRunner()
        warmup=bars[start_index:start_index+249]
        runner.warmup(warmup)
        event_counts=Counter();rsi_samples=[];last_rsi=None;funding_matches=0
        for bar in bars[start_index+249:]:
            ts=int(bar.timestamp.timestamp()*1000)
            rate=funding.get(ts,0.0)
            if ts in funding:funding_matches+=1
            events=runner.tick(bar,rate)
            for event in events:event_counts[event.split(" ",1)[0]]+=1
            if runner.state.last_4h_bar_ts==bar.timestamp and runner.state.last_rsi_value is not None:
                last_rsi=runner.state.last_rsi_value;rsi_samples.append(last_rsi)
        return {"runner":runner,"warmup_start":warmup[0].timestamp.isoformat(),
            "warmup_start_hour_utc":warmup[0].timestamp.hour,
            "processed_bars":len(bars)-start_index-249,"last_rsi":last_rsi,
            "rsi_observations":len(rsi_samples),"event_counts":dict(event_counts),
            "funding_matches":funding_matches}

    primary=replay(0)
    aligned_index=next((i for i,b in enumerate(bars) if b.timestamp.hour%4==0 and b.timestamp.minute==0),None)
    aligned=replay(aligned_index) if aligned_index is not None and len(bars)-aligned_index>=250 else None
    runner=primary["runner"]
    sensitivity=None
    if aligned is not None:
        sensitivity={"aligned_warmup_start_utc":aligned["warmup_start"],
            "unaligned_warmup_start_utc":primary["warmup_start"],
            "aligned_trade_count":len(aligned["runner"].trades),
            "unaligned_trade_count":len(runner.trades),
            "trade_count_differs":len(aligned["runner"].trades)!=len(runner.trades),
            "aligned_event_counts":aligned["event_counts"],
            "unaligned_event_counts":primary["event_counts"],
            "last_rsi_differs":aligned["last_rsi"]!=primary["last_rsi"]}
    return {"strategy":"B_BALANCED / b_balanced_3x","symbol":"BTC-SWAP-USDT","hourly_bars":len(bars),
        "data_start_utc":bars[0].timestamp.isoformat(),"data_end_utc":bars[-1].timestamp.isoformat(),
        "warmup_bars":249,"warmup_start_utc":primary["warmup_start"],
        "rsi_sampling_phase_aligned_to_utc_4h":primary["warmup_start_hour_utc"]%4==0,
        "processed_bars":primary["processed_bars"],"last_rsi":primary["last_rsi"],
        "rsi_observations":primary["rsi_observations"],"regime_active":runner.state.regime_active,
        "open_position_at_end":runner.state.position_state in {"open","pending_exit"},
        "position_state_at_end":runner.state.position_state,"event_counts":primary["event_counts"],
        "completed_trades":len(runner.trades),"trade_exit_reasons":dict(Counter(t.exit_reason for t in runner.trades)),
        "funding":{**funding_meta,"settlements_matched_to_processed_hourly_bars":primary["funding_matches"]},
        "warmup_phase_sensitivity":sensitivity,
        "validation":"production BBalancedRunner.warmup()/tick() reused directly; replay also compares arbitrary initial warmup phase against first UTC 4h-aligned warmup to expose sampling-phase dependence",
        "warning":"The live RSI implementation samples rsi_buffer[::4]. If the initial warmup's first bar is not UTC 4h-aligned, sampled closes are phase-shifted; this report compares both phases but does not modify live code."}

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--data",default="research-data")
    ap.add_argument("--out",default="research-data")
    args=ap.parse_args()
    root=Path(args.data)
    results={"source":"Toobit public historical candles",
        "scope":"Historical signal and entry/exit-condition replay for current live strategy modules",
        "safety":"read-only; no account or order APIs imported or called",
        "strategies":{"ST_BB":audit_st_bb(root),"DONCHIAN":audit_donchian(root),"B_BALANCED":audit_b_balanced(root)},
        "limitations":["This run validates signal calculations and entry/exit state transitions, not exchange fills or portfolio PnL.",
            "Historical mark-price candles and historical order-book snapshots are not collected; stop execution and IOC slippage cannot be fill-accurately simulated.",
            "ST_BB and DONCHIAN portfolio sizing/rebalancing are not simulated as account-level fills.",
            "B_BALANCED funding records may cover only a bounded public history page; funding-adjusted PnL is not certified unless coverage spans the full test interval."]}
    dest=Path(args.out);dest.mkdir(parents=True,exist_ok=True)
    (dest/"three_strategy_backtest.json").write_text(json.dumps(results,indent=2,default=str),encoding="utf-8")
    print(json.dumps(results,indent=2,default=str))

if __name__=="__main__":
    main()
