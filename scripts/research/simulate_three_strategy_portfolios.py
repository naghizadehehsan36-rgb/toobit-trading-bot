#!/usr/bin/env python3
"""Independent $10 portfolio replay for the three live Toobit strategies.

Uses the production signal functions/state machine. Portfolio fills are modeled
at next completed-bar close-to-close returns; this is NOT exchange-fill exact.
No authenticated client, account, order, leverage, or position APIs are used.
"""
from __future__ import annotations
import csv, json, sys
from collections import Counter
from pathlib import Path
from datetime import datetime, timezone
from decimal import Decimal

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from toobit.supertrend_bollinger import indicator_series
from toobit.ensemble_trend_following import _signal as donchian_signal, _target_weights
from toobit.b_balanced_3x import BBalancedRunner, MarketBar, SOURCE_CONFIG

UNIVERSE=("BTC","DOGE","ETH","HYPE","LINK","SOL","SUI","VVV","XPL","XRP","ZEC")
INITIAL=10.0
FEE_PER_SIDE=0.0005
SLIPPAGE_PER_SIDE=0.00045

def rows(path):
    with path.open(newline="",encoding="utf-8") as f: return list(csv.DictReader(f))

def read_segments(root, coin):
    raw=rows(root/f"toobit_12h_{coin}.csv")
    valid=[]
    for r in raw:
        t=int(r["open_time_ms"]); o,h,l,c=map(Decimal,(r["open"],r["high"],r["low"],r["close"]))
        if min(o,h,l,c)<=0 or h<max(o,c,l) or l>min(o,c,h): continue
        valid.append([t,o,h,l,c,Decimal(r["quote_volume"])])
    segments=[]; cur=[]
    for x in valid:
        if cur and x[0]-cur[-1][0]!=43_200_000: segments.append(cur);cur=[]
        cur.append(x)
    if cur: segments.append(cur)
    out=[]
    for seg in segments:
        daily=[]
        for i in range(len(seg)-1):
            a,b=seg[i],seg[i+1]
            if a[0]%86_400_000==43_200_000 and b[0]==a[0]+43_200_000:
                daily.append({"ts":a[0],"open":float(a[1]),"high":float(max(a[2],b[2])),
                    "low":float(min(a[3],b[3])),"close":float(b[4])})
        if len(daily)>=101: out.extend(daily)
    return {x["ts"]:x for x in out}

def portfolio_replay(root, strategy):
    histories={c:read_segments(root,c) for c in UNIVERSE}
    common=sorted(set.intersection(*(set(v) for v in histories.values())))
    if len(common)<102: raise RuntimeError(f"{strategy}: insufficient common daily sessions ({len(common)})")
    weights={}; equity=INITIAL; peak=INITIAL; maxdd=0.0; turnover_total=0.0
    fees=0.0; slippage=0.0; transitions=0; trade_count=0; wins=0; losses=0
    closed=[]; prev_prices={}
    for ix,ts in enumerate(common):
        bars={c:histories[c][ts] for c in UNIVERSE}
        if ix:
            pnl_pct=0.0
            for symbol,w in weights.items():
                coin=symbol.split("-",1)[0]
                prev=histories[coin][common[ix-1]]["close"]
                now=bars[coin]["close"]
                pnl_pct += w*(now/prev-1)
            equity *= max(0.0,1+pnl_pct)
            for c in UNIVERSE:
                prev_prices[c]=bars[c]["close"]
        if ix < 100: continue
        # Signals use only the completed bar at this timestamp.
        active={}
        for c in UNIVERSE:
            seq=[histories[c][t] for t in common[:ix+1]]
            if strategy=="ST_BB":
                from toobit.supertrend_bollinger import DailyBar
                db=[DailyBar(x["ts"],x["ts"]+86_400_000,Decimal(str(x["open"])),
                    Decimal(str(x["high"])),Decimal(str(x["low"])),Decimal(str(x["close"])),Decimal("0")) for x in seq]
                sig=bool(indicator_series(db[-500:])["long_signal"][-1])
                if sig: active[f"{c}-SWAP-USDT"]={"symbol":f"{c}-SWAP-USDT"}
            else:
                from types import SimpleNamespace
                db=[SimpleNamespace(open=Decimal(str(x["open"])),high=Decimal(str(x["high"])),
                    low=Decimal(str(x["low"])),close=Decimal(str(x["close"]))) for x in seq]
                side,atr,score=donchian_signal(db[-500:])
                if side and atr and atr>0:
                    active[f"{c}-SWAP-USDT"]={"symbol":f"{c}-SWAP-USDT","side":side,"atr_pct":atr}
        if strategy=="ST_BB":
            target={k:min(.20,1/len(active)) for k in active} if active else {}
        else:
            target={k:float(v)*int(active[k]["side"]) for k,v in _target_weights(list(active.values())).items()}
        # Daily target portfolio rebalance is executed after the signal close;
        # transaction costs are charged on one-way turnover.
        keys=set(weights)|set(target); turnover=sum(abs(target.get(k,0)-weights.get(k,0)) for k in keys)
        cost_rate=FEE_PER_SIDE+SLIPPAGE_PER_SIDE
        cost=equity*turnover*cost_rate
        fees+=equity*turnover*FEE_PER_SIDE; slippage+=equity*turnover*SLIPPAGE_PER_SIDE
        equity=max(0.0,equity-cost)
        transitions+=sum(1 for k in keys if (weights.get(k,0)>0)!=(target.get(k,0)>0) or (weights.get(k,0)<0)!=(target.get(k,0)<0))
        trade_count+=sum(1 for k in keys if (weights.get(k,0)==0 and target.get(k,0)!=0) or (weights.get(k,0)*target.get(k,0)<0))
        exit_count+=sum(1 for k in keys if (weights.get(k,0)!=0 and target.get(k,0)==0) or (weights.get(k,0)*target.get(k,0)<0))
        weights=target
        peak=max(peak,equity);maxdd=max(maxdd,(peak-equity)/peak if peak else 0)
    # Liquidate the remaining marked portfolio at the final close.
    final_turnover=sum(abs(v) for v in weights.values()); exit_cost=equity*final_turnover*(FEE_PER_SIDE+SLIPPAGE_PER_SIDE)
    fees+=equity*final_turnover*FEE_PER_SIDE;slippage+=equity*final_turnover*SLIPPAGE_PER_SIDE
    equity=max(0.0,equity-exit_cost)
    return {"strategy":strategy,"initial_equity_usdt":INITIAL,"ending_equity_usdt":round(equity,8),
        "net_pnl_usdt":round(equity-INITIAL,8),"net_return_pct":round((equity/INITIAL-1)*100,4),
        "max_drawdown_pct":round(maxdd*100,4),"entry_events":trade_count,
        "signal_state_transitions":transitions,"fees_usdt":round(fees,8),
        "slippage_cost_usdt":round(slippage,8),"funding_usdt":None,
        "data_start_utc":datetime.fromtimestamp(common[0]/1000,timezone.utc).isoformat(),
        "data_end_utc":datetime.fromtimestamp(common[-1]/1000,timezone.utc).isoformat(),
        "common_daily_sessions":len(common),"max_gross_exposure_multiple":1.0,
        "per_symbol_cap":0.20,
        "execution_model":"close-to-close daily portfolio returns; signal formed on completed daily candle; target weights applied after that close; one-way turnover cost charged",
        "limitations":["No historical mark-price/order-book/fill data; modeled slippage is 0.045% per side and taker fee 0.05% per side.",
        "No exchange minQty/stepSize/contractMultiplier filters applied; $2 target slices may be below Toobit minimum order size.",
        "Funding unavailable for these two portfolios; funding PnL excluded.",
        "This is a portfolio-level approximation, not an exchange-fill-accurate or live-order simulation."]}

def balanced_replay(root):
    p=root/"toobit_1h_BTC.csv"
    bars=[]
    for r in rows(p):
        ts=datetime.fromtimestamp(int(r["open_time_ms"])/1000,timezone.utc)
        vals=[float(r[k]) for k in ("open","high","low","close","volume")]
        bars.append(MarketBar(ts,*vals))
    if len(bars)<250: raise RuntimeError("B_BALANCED: fewer than 250 hourly bars")
    for a,b in zip(bars,bars[1:]):
        if int((b.timestamp-a.timestamp).total_seconds()*1000)!=3_600_000: raise RuntimeError("B_BALANCED hourly gap")
    funding={}
    fp=root/"toobit_funding_BTC.csv"
    if fp.exists():
        for r in rows(fp):
            try: funding[int(r["settle_time_ms"])]=float(r["settle_rate"])
            except (ValueError,KeyError): pass
    runner=BBalancedRunner();runner.warmup(bars[:249])
    for b in bars[249:]: runner.tick(b,funding.get(int(b.timestamp.timestamp()*1000),0.0))
    trades=runner.trades; equity=INITIAL;peak=INITIAL;maxdd=0.0; wins=0
    for t in trades:
        equity=max(0.0,equity+t.net_pnl*equity)
        peak=max(peak,equity);maxdd=max(maxdd,(peak-equity)/peak if peak else 0)
        if t.net_pnl>0:wins+=1
    return {"strategy":"B_BALANCED","initial_equity_usdt":INITIAL,"ending_equity_usdt":round(equity,8),
        "net_pnl_usdt":round(equity-INITIAL,8),"net_return_pct":round((equity/INITIAL-1)*100,4),
        "max_drawdown_pct":round(maxdd*100,4),"completed_trades":len(trades),
        "wins":wins,"losses":len(trades)-wins,"win_rate_pct":round(wins/len(trades)*100,4) if trades else 0,
        "exit_reasons":dict(Counter(t.exit_reason for t in trades)),
        "fees_and_slippage_embedded_in_live_runner":True,
        "funding_records_available":len(funding),"funding_coverage":"bounded public history page; incomplete coverage is possible",
        "data_start_utc":bars[0].timestamp.isoformat(),"data_end_utc":bars[-1].timestamp.isoformat(),
        "position_notional_rule":"2.0x equity notional from live runner (exchange leverage 3x); normalized runner PnL compounded on $10",
        "limitations":["Runner trade return is replayed proportionally on equity; exchange contract minQty/stepSize and risk-tier feasibility are not applied.",
        "Funding is applied only when a public funding record timestamp matches a processed hourly bar; coverage is not certified for the full interval.",
        "Stop/exit fills use candle OHLC model in the live runner, not historical mark-price/order-book fills."]}

def main():
    import argparse
    ap=argparse.ArgumentParser();ap.add_argument("--data",default="research-data");ap.add_argument("--out",default="research-data")
    a=ap.parse_args();root=Path(a.data);dest=Path(a.out);dest.mkdir(parents=True,exist_ok=True)
    report={"initial_equity_per_strategy_usdt":INITIAL,"accounts_are_independent":True,
        "safety":"offline replay only; no API client, credentials, account, leverage, order, or position endpoints",
        "cost_assumptions":{"ST_BB_and_DONCHIAN":{"taker_fee_per_side":FEE_PER_SIDE,"slippage_per_side":SLIPPAGE_PER_SIDE},
            "B_BALANCED":"uses fee/slippage parameters in production BBalancedRunner"},
        "strategies":{"ST_BB":portfolio_replay(root,"ST_BB"),
            "DONCHIAN":portfolio_replay(root,"DONCHIAN"),"B_BALANCED":balanced_replay(root)}}
    (dest/"portfolio_simulation_10usdt.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
    print(json.dumps(report,indent=2))
if __name__=="__main__":main()
