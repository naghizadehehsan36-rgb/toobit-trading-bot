#!/usr/bin/env python3
"""Read-only Toobit XS momentum research: exhaustive daily-kline pagination + backtest."""
from __future__ import annotations
import csv, json, os, time, urllib.parse, urllib.request, urllib.error
from datetime import datetime, timezone
from pathlib import Path
import numpy as np
import pandas as pd

BASE="https://api.toobit.com"
OUT=Path("research/portfolio_lab/data")
OUT.mkdir(parents=True, exist_ok=True)
HEADERS={"Accept":"application/json","User-Agent":"toobit-xs-momentum-research/1.0"}
DAY=86_400_000

def get(path, params=None, retries=5):
    url=BASE+path
    if params: url += "?"+urllib.parse.urlencode(params)
    for attempt in range(retries):
        try:
            req=urllib.request.Request(url,headers=HEADERS)
            with urllib.request.urlopen(req,timeout=30) as resp:
                data=json.loads(resp.read().decode())
            if isinstance(data,dict) and data.get("code") not in (None,200):
                raise RuntimeError(f"API {data.get('code')}: {data.get('msg')}")
            return data
        except Exception:
            if attempt+1==retries: raise
            time.sleep(min(2**attempt,20))
    return []

def main():
    now=int(time.time()*1000)
    info=get("/api/v1/exchangeInfo")
    contracts=info.get("contracts",[]) if isinstance(info,dict) else []
    # Current active, linear, USDT-margined perpetuals. Delisted historical
    # contracts are not discoverable from this endpoint; this is reported as survivorship bias.
    universe=sorted({c["symbol"] for c in contracts
        if c.get("status")=="TRADING" and c.get("inverse") is False
        and c.get("quoteAsset")=="USDT" and "-SWAP-USDT" in c.get("symbol","")})
    (OUT/"universe.json").write_text(json.dumps({
        "retrieved_utc":datetime.now(timezone.utc).isoformat(),
        "contracts_in_exchange_info":len(contracts),"eligible_active_linear_usdt":len(universe),
        "symbols":universe,"selection":"current TRADING linear USDT-M perpetuals; delisted contracts unavailable"
    },indent=2))
    rows=[]; coverage=[]; failures=[]
    for n,symbol in enumerate(universe,1):
        cursor=0; seen=set(); count=0; first=None; last=None
        try:
            # Backward pagination: Toobit caps each response at 1000 bars.
            # Repeatedly move endTime to just before the oldest bar returned.
            end_cursor=now
            for page in range(100):
                data=get("/quote/v1/klines",{"symbol":symbol,"interval":"1d",
                    "startTime":0,"endTime":end_cursor,"limit":1000})
                if not isinstance(data,list) or not data: break
                fresh=[]
                for k in data:
                    if not isinstance(k,list) or len(k)<6: continue
                    ts=int(k[0])
                    if ts in seen: continue
                    seen.add(ts); fresh.append(k)
                if not fresh: break
                fresh.sort(key=lambda x:int(x[0]))
                for k in fresh:
                    ts=int(k[0]); first=ts if first is None else min(first,ts); last=ts if last is None else max(last,ts)
                    rows.append({"symbol":symbol,"time":ts,"open":float(k[1]),"high":float(k[2]),
                        "low":float(k[3]),"close":float(k[4]),"volume":float(k[5]),
                        "quote_volume":float(k[7]) if len(k)>7 else np.nan})
                count+=len(fresh)
                oldest=min(int(k[0]) for k in fresh)
                next_end=oldest-1
                if next_end>=end_cursor or len(data)<1000: break
                end_cursor=next_end
                time.sleep(0.12)
            coverage.append({"symbol":symbol,"bars":count,
                "first_utc":datetime.fromtimestamp(first/1000,timezone.utc).isoformat() if first else None,
                "last_utc":datetime.fromtimestamp(last/1000,timezone.utc).isoformat() if last else None})
        except Exception as e:
            failures.append({"symbol":symbol,"error":str(e)})
        print(f"[{n}/{len(universe)}] {symbol}: {count} daily bars",flush=True)
        time.sleep(0.12)
    bars=pd.DataFrame(rows)
    if bars.empty: raise RuntimeError("No daily klines were returned by Toobit")
    bars=bars.drop_duplicates(["symbol","time"]).sort_values(["symbol","time"])
    bars.to_csv(OUT/"daily_ohlcv.csv",index=False)
    (OUT/"coverage.json").write_text(json.dumps({"coverage":coverage,"failures":failures},indent=2))
    # Funding history is paginated by ID. The API returns recent rows by default;
    # pass endId just below the oldest ID from the previous page to walk backward.
    funding=[]; funding_status=[]
    for n,symbol in enumerate(universe,1):
        seen_ids=set(); count=0; cursor=None; pages=0; pagination_ok=True
        try:
            for page in range(100):
                params={"symbol":symbol,"limit":1000}
                if cursor is not None: params["endId"]=cursor
                data=get("/api/v1/futures/historyFundingRate",params)
                if not isinstance(data,list) or not data: break
                fresh=[]
                for x in data:
                    fid=str(x.get("id",""))
                    if not fid or fid in seen_ids: continue
                    seen_ids.add(fid); fresh.append(x)
                if not fresh: break
                for x in fresh:
                    funding.append({"symbol":symbol,"id":str(x.get("id","")),
                        "settleTime":int(x["settleTime"]),"settleRate":float(x["settleRate"]),
                        "period":x.get("period","")})
                count+=len(fresh); pages+=1
                oldest=min(int(x["id"]) for x in fresh)
                next_cursor=oldest-1
                if cursor is not None and next_cursor>=cursor:
                    pagination_ok=False; break
                if len(data)<1000: break
                cursor=next_cursor
                time.sleep(0.12)
            funding_status.append({"symbol":symbol,"records":count,"pages":pages,
                "pagination":"backward endId cursor" if pagination_ok else "cursor did not move; incomplete",
                "completeness":"reached response shorter than 1000 or no older records" if pagination_ok else "not certified"})
        except Exception as e:
            funding_status.append({"symbol":symbol,"records":count,"pages":pages,"error":str(e),
                "completeness":"partial"})
        print(f"[funding {n}/{len(universe)}] {symbol}: {count} records, {pages} pages",flush=True)
        time.sleep(0.12)
    pd.DataFrame(funding).drop_duplicates(["symbol","id"]).to_csv(OUT/"funding_history.csv",index=False)
    (OUT/"funding_coverage.json").write_text(json.dumps(funding_status,indent=2))
    run_backtest(bars, pd.DataFrame(funding), coverage, failures, funding_status)

def run_backtest(bars, funding, coverage, failures, funding_status):
    close=bars.pivot(index="time",columns="symbol",values="close").sort_index()
    close.index=pd.to_datetime(close.index,unit="ms",utc=True)
    # Use completed daily closes only. Momentum is 14 sessions with a one-day skip;
    # volatility is trailing 20 daily returns. Positions earn next-session returns.
    ret=close.pct_change(fill_method=None)
    mom=close.shift(2)/close.shift(16)-1
    vol=ret.shift(1).rolling(20,min_periods=15).std()
    score=mom/vol.replace(0,np.nan)
    weights=pd.DataFrame(0.0,index=score.index,columns=score.columns)
    for ts,row in score.iterrows():
        valid=row.dropna()
        if len(valid)<10: continue
        k=max(1,int(np.floor(len(valid)*0.20)))
        ranked=valid.sort_values()
        shorts=ranked.index[:k]; longs=ranked.index[-k:]
        weights.loc[ts,longs]=0.5/k
        weights.loc[ts,shorts]=-0.5/k
    # Rebalance after close; hold weights for next day.
    held=weights.shift(1).fillna(0)
    gross=(held*ret).sum(axis=1).fillna(0)
    turnover=held.diff().abs().sum(axis=1).fillna(held.abs().sum(axis=1))
    # Conservative round-trip assumption: 5 bps fee + 4.5 bps slippage per side.
    costs=turnover*(0.0005+0.00045)
    funding_daily=pd.Series(0.0,index=close.index)
    funding_note="not applied: incomplete funding history or no reliable matching coverage"
    if not funding.empty and {"symbol","settleTime","settleRate"}.issubset(funding.columns):
        f=funding.copy()
        f["date"]=pd.to_datetime(f["settleTime"],unit="ms",utc=True).dt.floor("D")
        for _,r in f.iterrows():
            if r["symbol"] in held.columns and r["date"] in funding_daily.index:
                # Funding rate is paid on position notional; positive rate costs longs.
                funding_daily.loc[r["date"]] += -float(held.loc[r["date"],r["symbol"]])*float(r["settleRate"])
        funding_note="matched observed funding events only; coverage is bounded to API response pages and not certified complete"
    net=gross-costs+funding_daily
    net=net.replace([np.inf,-np.inf],np.nan).dropna()
    if len(net)<60: raise RuntimeError(f"Insufficient common portfolio history for meaningful test: {len(net)} days")
    split=int(len(net)*0.70)
    def metrics(x):
        eq=(1+x).cumprod()
        dd=eq/eq.cummax()-1
        gains=x[x>0].sum(); losses=-x[x<0].sum()
        years=len(x)/365.25
        return {"sessions":int(len(x)),"start":x.index[0].isoformat(),"end":x.index[-1].isoformat(),
            "total_return_pct":float((eq.iloc[-1]-1)*100),
            "cagr_pct":float((eq.iloc[-1]**(1/years)-1)*100) if eq.iloc[-1]>0 else None,
            "max_drawdown_pct":float(dd.min()*100),
            "sharpe_daily_sqrt365":float(x.mean()/x.std()*np.sqrt(365)) if x.std()>0 else None,
            "daily_profit_factor_proxy":float(gains/losses) if losses>0 else None,
            "positive_days_pct":float((x>0).mean()*100)}
    report={"strategy":"XS_MOMENTUM","method":"cross-sectional 14d momentum, 1d skip, score=momentum/20d volatility; long top quintile, short bottom quintile; 0.5x gross long + 0.5x gross short; daily close rebalance",
        "universe":{"active_current_contracts":len(coverage),"contracts_with_data":int(bars.symbol.nunique()),
            "survivorship_bias":"Current exchangeInfo only; delisted contracts not discoverable in this collector."},
        "data":{"first_bar":pd.to_datetime(bars.time.min(),unit="ms",utc=True).isoformat(),
            "last_bar":pd.to_datetime(bars.time.max(),unit="ms",utc=True).isoformat(),
            "fully_common_universe_days":int(close.dropna().shape[0]),"days_with_10plus_assets":int((close.notna().sum(axis=1)>=10).sum()),"daily_rows":int(len(bars)),
            "funding_records":int(len(funding)),"funding_treatment":funding_note},
        "costs":{"taker_fee_per_side_bps":5,"slippage_per_side_bps":4.5,"turnover_cost":"turnover * (fee + slippage)"},
        "full_sample":metrics(net),"in_sample_70pct":metrics(net.iloc[:split]),
        "out_of_sample_30pct":metrics(net.iloc[split:]),
        "limitations":["Not historical order-book/fill simulation.","Daily OHLCV cannot model intraday stop execution.",
            "Funding pagination uses backward endId cursors; per-symbol coverage is reported and must be checked for cursor exhaustion.",
            "Current active universe introduces survivorship bias.","Missing daily candles are not forward-filled; returns are computed only when adjacent observations exist.","Daily PF is a daily-return proxy, not trade-level PF.",
            "Minimum order sizes/step sizes and contract multipliers are exported in exchangeInfo but not used to model $10 account feasibility."],
        "collection":{"failed_symbols":failures,"coverage":coverage,"funding_coverage":funding_status}}
    (OUT/"xs_momentum_backtest.json").write_text(json.dumps(report,indent=2))
    daily=pd.DataFrame({"gross_return":gross,"turnover":turnover,"estimated_cost":costs,
        "funding_return_observed_only":funding_daily,"net_return":net,"equity":(1+net).cumprod()})
    daily.to_csv(OUT/"xs_momentum_daily_returns.csv",index_label="date")
    # Daily strategy returns for future correlation analysis.
    print(json.dumps({k:v for k,v in report.items() if k!="collection"},indent=2),flush=True)

if __name__=="__main__": main()
