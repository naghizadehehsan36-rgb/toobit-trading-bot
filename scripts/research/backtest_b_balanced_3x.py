#!/usr/bin/env python3
"""Code-faithful, long-only B_balanced_3x research backtest on Toobit CSVs.

Ports the upstream PaperRunnerV2 state-machine semantics. No exchange access.
"""
import argparse, csv, json, math
from datetime import datetime, timezone
from pathlib import Path
from collections import Counter

CFG = dict(rsi_period=20, rsi_threshold=70.0, pullback=.0075, breakout=.0025,
           max_entries=6, cooldown=2, hold=24, frac=2.0,
           alpha=.0125, catastrophe=.025, fee=.0005, slip=.0001)

def read_rows(path):
    with open(path, newline="", encoding="utf-8") as f:
        rows=list(csv.DictReader(f))
    out=[]
    for r in rows:
        t=int(r["open_time_ms"])
        out.append(dict(ts=datetime.fromtimestamp(t/1000,timezone.utc),
            open=float(r["open"]),high=float(r["high"]),low=float(r["low"]),close=float(r["close"])))
    return out

def rsi(closes, period):
    if len(closes)<period+1: return None
    ds=[closes[i]-closes[i-1] for i in range(len(closes)-period,len(closes))]
    up=sum(max(x,0) for x in ds)/period
    dn=sum(max(-x,0) for x in ds)/period
    return 100.0 if dn==0 else 100-100/(1+up/dn)

def run(bars, funding_rows):
    funding={}
    for x in funding_rows:
        try: funding[int(x["settle_time_ms"])]=float(x["settle_rate"])
        except (ValueError,TypeError,KeyError): pass
    closes=[]; active=False; zone=None; zone_id=0; pos=None; pending=None
    bars_since_exit=999; trades=[]; regime_events=0
    def close_trade(bar,reason,price):
        raw=(price-pos["entry"])/pos["entry"]
        gross=raw*CFG["frac"]
        costs=2*(CFG["fee"]+CFG["slip"])*CFG["frac"]
        net=gross+pos["funding"]-costs
        trades.append(dict(entry_time=pos["entry_ts"],exit_time=bar["ts"].isoformat(),
            entry=pos["entry"],exit=price,entry_type=pos["kind"],zone=pos["zone"],
            exit_reason=reason,hold_bars=pos["held"],gross_return=gross,
            funding_return=pos["funding"],cost_return=-costs,net_return=net,
            max_adverse=pos["adverse"]))
    for i,b in enumerate(bars):
        # 1. Fill previous bar's queued order at this bar's open
        if pending:
            if pending["type"]=="entry":
                p=b["open"]; pos=dict(entry=p,alpha=p*(1-CFG["alpha"]),
                    cat=p*(1-CFG["catastrophe"]),held=0,zone= pending["zone"],
                    entry_n=pending["entry_n"],kind=pending["kind"],funding=0.0,adverse=0.0,
                    entry_ts=b["ts"].isoformat())
            elif pending["type"]=="exit" and pos:
                close_trade(b,pending["reason"],b["open"])
                pos=None; bars_since_exit=0
            pending=None
        closes.append(b["close"])
        # 2. Original runner samples every 4th 1h close at UTC hours divisible by 4
        if b["ts"].hour%4==0 and b["ts"].minute==0:
            sampled=closes[::4] if len(closes)>=4 else closes
            rv=rsi(sampled,CFG["rsi_period"])
            now=rv is not None and rv>CFG["rsi_threshold"]
            if now and not active:
                zone_id+=1; zone=dict(id=zone_id,entries=0,high=b["close"],start=b["ts"].isoformat())
                active=True; regime_events+=1
            elif not now and active:
                active=False
            elif now and zone and b["close"]>zone["high"]:
                zone["high"]=b["close"]
        # funding settles on timestamp and only when a position is already open
        ts=int(b["ts"].timestamp()*1000)
        if pos and ts in funding:
            pos["funding"]-=funding[ts]*CFG["frac"]
        # 3. open position management
        if pos:
            pos["adverse"]=max(pos["adverse"],(pos["entry"]-b["low"])/pos["entry"])
            if b["low"]<=pos["cat"]:
                close_trade(b,"catastrophe_stop",pos["cat"]); pos=None
                bars_since_exit=0
            elif b["close"]<=pos["alpha"]:
                pending={"type":"exit","reason":"alpha_stop"}
            else:
                pos["held"]+=1
                if pos["held"]>=CFG["hold"]:
                    pending={"type":"exit","reason":"time_stop"}
        # 4. entry checks only when flat and no pending order
        if pos is None and pending is None and active and zone:
            bars_since_exit+=1
            if zone["entries"]<CFG["max_entries"] and not (zone["entries"]>0 and bars_since_exit<CFG["hold"]+CFG["cooldown"]):
                if zone["entries"]==0:
                    kind="base"
                else:
                    pull=(zone["high"]-b["close"])/zone["high"]>=CFG["pullback"]
                    brk=(b["close"]-zone["high"])/zone["high"]>=CFG["breakout"]
                    kind="reentry_pullback" if pull else ("reentry_breakout" if brk else None)
                if kind:
                    zone["entries"]+=1
                    pending={"type":"entry","zone":zone["id"],"entry_n":zone["entries"],"kind":kind}
            if b["close"]>zone["high"]: zone["high"]=b["close"]
    if pos:
        close_trade(bars[-1],"end_of_series",bars[-1]["close"])
    return trades,regime_events

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--data",default="research-data")
    args=ap.parse_args()
    root=Path(args.data)
    bars=read_rows(root/"toobit_1h_klines.csv")
    fpath=root/"toobit_funding_history.csv"
    funds=list(csv.DictReader(open(fpath,encoding="utf-8"))) if fpath.exists() else []
    trades,regimes=run(bars,funds)
    pnls=[x["net_return"] for x in trades]
    wins=[x for x in pnls if x>0]; losses=[x for x in pnls if x<0]
    eq=1.0; peak=1.0; maxdd=0.0
    for p in pnls:
        eq*=1+p; peak=max(peak,eq); maxdd=max(maxdd,(peak-eq)/peak)
    gross_win=sum(wins); gross_loss=abs(sum(losses))
    summary=dict(strategy="B_balanced_3x (upstream state-machine port)",
        symbol="BTC-SWAP-USDT",interval="1h",first_bar=bars[0]["ts"].isoformat(),
        last_bar=bars[-1]["ts"].isoformat(),bars=len(bars),regime_zones=regimes,
        trades=len(trades),wins=len(wins),losses=len(losses),
        win_rate=len(wins)/len(trades) if trades else 0,
        profit_factor=gross_win/gross_loss if gross_loss else None,
        compounded_return=eq-1,max_drawdown=maxdd,
        avg_trade_return=sum(pnls)/len(pnls) if pnls else 0,
        fees_slippage_per_round_trip=2*(CFG["fee"]+CFG["slip"])*CFG["frac"],
        funding_records=len(funds),
        caveats=["Faithful port of source runner semantics; source RSI sampling is every fourth item in a 1h close buffer.",
        "Long-only; notional fraction is 2.0x equity as coded in upstream paper runner.",
        "Uses candle low for catastrophe stop; no historical mark-price candle series is available in this dataset.",
        "Alpha/time exits fill next hourly open; catastrophe fills at stop level even through gaps.",
        "Funding is applied only when a settlement timestamp exactly matches an hourly bar open.",
        "No exchange liquidation, contract multiplier, min-order, or dynamic fees modelled."])
    (root/"B_balanced_3x_backtest.json").write_text(json.dumps(summary,indent=2))
    with open(root/"B_balanced_3x_trades.csv","w",newline="",encoding="utf-8") as f:
        w=csv.DictWriter(f,fieldnames=list(trades[0]) if trades else ["no_trades"]); w.writeheader(); w.writerows(trades)
    print(json.dumps(summary,indent=2))
if __name__=="__main__": main()
