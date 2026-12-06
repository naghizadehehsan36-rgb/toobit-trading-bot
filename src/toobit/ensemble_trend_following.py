"""Ensemble Donchian Trend Following, matching the Toobit research specification."""
from __future__ import annotations
import os, time
from decimal import Decimal, ROUND_DOWN
from typing import Any

from .client import ToobitFuturesClient
from .market_data import ToobitMarketData
from .portfolio import (
    _open_positions, _find_position, _account_metrics, _gross_exposure, _bot_gross_exposure,
    _position_notional, _quantity_for_notional, _ensure_isolated_1x,
    _daily_loss_locked, MAX_GROSS_LEVERAGE,
)
from .sizing import contract_quantity_rules
from .supertrend_bollinger import TWELVE_HOURS_MS, pair_12h_into_daily
from .ensemble_state import load_state, save_state

D = Decimal
UNIVERSE = ("BTC","DOGE","ETH","HYPE","LINK","SOL","SUI","VVV","XPL","XRP","ZEC")
CHANNELS = (20,55,100)
MAX_ASSET_WEIGHT = D("0.20")
REBALANCE_BUFFER = D("0.20")
FEE_SLIPPAGE_CAP = D("0.00045")
STATE_PATH_DEFAULT = ".state/strategies/ensemble_trend_following.json"

def _dec(value: Any, name: str) -> Decimal:
    result = D(str(value))
    if not result.is_finite(): raise ValueError(f"non-finite {name}")
    return result

def _atr_pct(bars: list[Any], period: int = 20) -> list[Decimal | None]:
    tr=[]
    for i,b in enumerate(bars):
        prev=bars[i-1].close if i else b.close
        tr.append(max(b.high-b.low, abs(b.high-prev), abs(b.low-prev)))
    out=[None]*len(bars)
    if len(tr) >= period:
        value=sum(tr[:period],D("0"))/period
        out[period-1]=value/bars[period-1].close
        for i in range(period,len(tr)):
            value=(value*(period-1)+tr[i])/period
            out[i]=value/bars[i].close
    return out

def _signal(bars: list[Any]) -> tuple[int, Decimal | None, int]:
    if len(bars) < 101: raise ValueError("at least 101 complete daily bars required")
    i=len(bars)-1
    close=bars[i].close
    votes=[]
    for n in CHANNELS:
        prior=bars[i-n:i]
        upper=max(x.high for x in prior)
        lower=min(x.low for x in prior)
        votes.append(1 if close>upper else (-1 if close<lower else 0))
    score=sum(votes)
    side=1 if score>=2 else (-1 if score<=-2 else 0)
    vol=_atr_pct(bars)[i]
    if side and (vol is None or vol<=0):
        raise ValueError("ATR percentage unavailable for active signal")
    return side, vol, score

def run_scan(client: Any) -> dict[str, Any]:
    market=ToobitMarketData(client)
    server=market.server_time()
    clock_offset=abs(int(time.time()*1000)-server)
    if clock_offset>1_000:
        raise RuntimeError(f"Local clock differs from Toobit by {clock_offset} ms; safe mode")
    exchange=client.get_exchange_info()
    contracts={}
    for row in exchange.get("contracts",[]):
        if not isinstance(row,dict): continue
        underlying=(row.get("underlying") or str(row.get("symbol","")).split("-",1)[0]).upper()
        if underlying in UNIVERSE and row.get("status")=="TRADING" and row.get("inverse") is False and row.get("quoteAsset")=="USDT":
            contracts[underlying]=row
    missing=sorted(set(UNIVERSE)-set(contracts))
    signals=[]; errors={}; session_ends=set()
    for coin in UNIVERSE:
        contract=contracts.get(coin)
        if not contract: continue
        symbol=str(contract["symbol"])
        try:
            rows=market.klines(symbol,interval="12h",limit=1000,
                start_time_ms=max(0,server-1000*TWELVE_HOURS_MS),end_time_ms=server)
            bars=pair_12h_into_daily(rows,server_time_ms=server)
            side,vol,score=_signal(bars)
            signals.append({"symbol":symbol,"underlying":coin,"side":("LONG" if side>0 else ("SHORT" if side<0 else None)),
                "signal":side,"score":score,"atr_pct":vol,"close":bars[-1].close,
                "daily_session_end_ms":bars[-1].end_time,"bars_available":len(bars)})
            session_ends.add(bars[-1].end_time)
        except Exception as exc:
            errors[symbol]=f"{type(exc).__name__}: {str(exc)[:180]}"
    if errors: raise RuntimeError(f"Ensemble scan incomplete; fail-closed: {errors}")
    if not signals: raise RuntimeError("No active symbols in the tested Ensemble universe")
    if len(session_ends)!=1: raise RuntimeError(f"Ensemble daily session mismatch: {sorted(session_ends)}")
    end=next(iter(session_ends))
    if end>server or server-end>24*60*60*1000+5*60*1000:
        raise RuntimeError("Ensemble latest common daily session is not closed/fresh")
    active=[x for x in signals if x["signal"]]
    return {"server_time_ms":server,"daily_session_end_ms":end,"signals":signals,
        "active":active,"missing_contracts":missing,"universe_loaded":[x["underlying"] for x in signals]}

def _target_weights(active: list[dict[str,Any]]) -> dict[str,Decimal]:
    raw={x["symbol"]:D("1")/_dec(x["atr_pct"],"atr_pct") for x in active}
    if not raw: return {}
    total=sum(raw.values(),D("0"))
    weights={s:min(MAX_ASSET_WEIGHT,v/total) for s,v in raw.items()}
    for _ in range(len(raw)+1):
        used=sum(weights.values(),D("0"))
        free=[s for s in raw if weights[s]<MAX_ASSET_WEIGHT]
        if used>=D("1") or not free: break
        remaining=D("1")-used
        denom=sum((raw[s] for s in free),D("0"))
        for s in free: weights[s]=min(MAX_ASSET_WEIGHT,weights[s]+remaining*raw[s]/denom)
    return weights

def _close(client: Any, symbol: str, side: str) -> dict[str,Any]:
    # Daily-signal exit uses a verified reduce-only IOC close; no stop is created or moved.
    result=client.close_position_with_ioc_and_preserve_stop(
        symbol,side,allow_live_close=True,require_stop=False,max_slippage=FEE_SLIPPAGE_CAP)
    if result.get("closed") is not True: raise RuntimeError("Exchange did not confirm flat position")
    return result

def _open(client: Any, state: dict, symbol: str, side: str, notional: Decimal) -> dict[str,Any]:
    positions=_open_positions(client)
    same=[x for x in positions if x["symbol"]==symbol]
    if same: raise RuntimeError(f"position already exists for {symbol}; ownership conflict")
    if notional<=0: raise ValueError("non-positive notional")
    _ensure_isolated_1x(client,symbol)
    mark=_dec(client.get_mark_price(symbol),"mark price")
    qty=_quantity_for_notional(client,symbol,notional,mark)
    order=client.place_ioc_limit_order(symbol=symbol,side=side,quantity_contracts=qty,
        planned_total_risk_usdt=None,allow_live_order=True,max_slippage=FEE_SLIPPAGE_CAP)
    filled=_dec(order.get("executedQuantity","0"),"executed quantity")
    if filled<=0: return {"symbol":symbol,"side":side,"action":"NOT_FILLED","executed_quantity":D("0"),"order_status":order.get("status")}
    rows=_open_positions(client)
    matches=[x for x in rows if x["symbol"]==symbol and x["side"]==side]
    if len(matches)!=1: raise RuntimeError(f"IOC fill on {symbol} could not be uniquely reconciled; do not retry")
    row=matches[0]
    if row.get("marginType")!="ISOLATED" or _dec(row.get("leverage","0"),"leverage")!=D("1"):
        raise RuntimeError(f"{symbol} fill failed isolated 1x verification; manual intervention required")
    key=f"{symbol}|{side}"
    state["positions"][key]={"symbol":symbol,"side":side,
        "quantity_contracts":str(row["position"]),"entry_price":str(row["avgPrice"]),
        "opened_at_ms":int(time.time()*1000),"strategy_id":"ensemble_trend_following"}
    return {"symbol":symbol,"side":side,"action":"ENTRY","executed_quantity":filled,
        "average_entry_price":_dec(order.get("averageFillPrice"),"average fill price"),
        "position_quantity":_dec(row["position"],"position quantity"),"order_status":order.get("status")}

def _add_to_owned_position(client: Any, state: dict, symbol: str, side: str, notional: Decimal) -> dict[str,Any]:
    rows=_open_positions(client)
    matches=[p for p in rows if p["symbol"]==symbol]
    if len(matches)!=1 or matches[0]["side"]!=side:
        raise RuntimeError(f"Cannot safely add to {symbol}: exchange position ownership is ambiguous")
    current=matches[0]
    if current.get("marginType")!="ISOLATED" or _dec(current.get("leverage","0"),"leverage")!=D("1"):
        raise RuntimeError(f"{symbol} existing position is not confirmed isolated 1x")
    mark=_dec(client.get_mark_price(symbol),"mark price")
    qty=_quantity_for_notional(client,symbol,notional,mark)
    order=client.place_ioc_limit_order(symbol=symbol,side=side,quantity_contracts=qty,
        planned_total_risk_usdt=None,allow_live_order=True,max_slippage=FEE_SLIPPAGE_CAP)
    filled=_dec(order.get("executedQuantity","0"),"executed quantity")
    if filled<=0:
        return {"symbol":symbol,"side":side,"action":"NOT_FILLED","executed_quantity":D("0"),"order_status":order.get("status")}
    updated=[p for p in _open_positions(client) if p["symbol"]==symbol and p["side"]==side]
    if len(updated)!=1:
        raise RuntimeError(f"Add fill on {symbol} could not be uniquely reconciled")
    row=updated[0]; key=f"{symbol}|{side}"
    state["positions"][key].update(quantity_contracts=str(row["position"]),entry_price=str(row["avgPrice"]))
    return {"symbol":symbol,"side":side,"action":"ADD","executed_quantity":filled,
        "average_entry_price":_dec(order.get("averageFillPrice"),"average fill price"),
        "position_quantity":_dec(row["position"],"position quantity"),"order_status":order.get("status")}

def execute(client: ToobitFuturesClient | None = None, *, allow_entries: bool=True, allow_exits: bool=True) -> dict[str,Any]:
    api=client or ToobitFuturesClient()
    scan=run_scan(api)
    path=os.getenv("TOOBIT_STRATEGY_STATE_PATH",STATE_PATH_DEFAULT)
    state=load_state(path)
    signal_map={x["symbol"]:x for x in scan["signals"]}
    active={x["symbol"]:x for x in scan["active"]}
    result={"strategy_id":"ensemble_trend_following","strategy":"Ensemble Trend Following (Donchian 20/55/100)",
        "mode":"ENSEMBLE_SCAN_COMPLETE","daily_session_end_ms":scan["daily_session_end_ms"],
        "analyzed_contracts":len(scan["signals"]),"active_signals":scan["active"],
        "missing_contracts":scan["missing_contracts"],"opened_positions":[],"closed_positions":[],
        "not_traded_opportunities":[],"external_positions":[],"entry_orders_sent":0,
        "last_processed_session_ms":state["last_processed_session_ms"]}
    if os.getenv("TOOBIT_LIVE_TRADING_ENABLED","").lower()!="true":
        result.update(mode="PREVIEW_ONLY",reason="Live trading gate closed; no mutations attempted")
        return result
    positions=_open_positions(api)
    # Manage only positions whose durable owner record is in this strategy's state file.
    for key,owned in list(state["positions"].items()):
        symbol,side=owned["symbol"],owned["side"]
        current=[p for p in positions if p["symbol"]==symbol]
        if not current:
            state["positions"].pop(key,None); save_state(path,state); continue
        if len(current)!=1 or current[0]["side"]!=side:
            raise RuntimeError(f"Ambiguous exchange position/owner mapping for {symbol}; refusing mutation")
        desired=signal_map.get(symbol,{}).get("side")
        if allow_exits and desired!=side:
            closed=_close(api,symbol,side)
            result["closed_positions"].append({"symbol":symbol,"side":side,"exchange_result":closed,
                "exit_reason":"fewer than two Donchian horizons remain aligned"})
            state["positions"].pop(key,None); save_state(path,state)
            positions=_open_positions(api)
    if not allow_entries:
        result["mode"]="ENSEMBLE_EXIT_RECONCILIATION"
        result["open_position_count"]=len(_open_positions(api)); return result
    if os.getenv("TOOBIT_AUTO_ENTRY_ENABLED","").lower()!="true":
        result.update(mode="PREVIEW_ONLY",reason="Auto-entry gate closed"); return result
    if scan["daily_session_end_ms"]<=int(state["last_processed_session_ms"]):
        result.update(mode="NO_NEW_DAILY_SESSION",reason="Completed daily session already processed")
        result["open_position_count"]=len(_open_positions(api)); return result
    now=int(time.time()*1000)
    locked,pnl=_daily_loss_locked(api,now)
    result["daily_net_pnl_usdt"]=pnl; result["daily_loss_locked"]=locked
    if locked:
        for x in active.values(): result["not_traded_opportunities"].append({"symbol":x["symbol"],"side":x["side"],"reason":"Shared daily loss limit reached"})
    else:
        positions=_open_positions(api)
        equity,available=_account_metrics(api,positions)
        gross=_bot_gross_exposure(api,positions,ensemble_state=state)
        result["account_equity_usdt"]=equity
        # The same bot-owned 1x allocation applies across both strategies, not manual
        # positions. Reduce only Ensemble-owned exposure when bot gross drifts
        # above equity; never touch another owner's position.
        if gross>equity:
            owned_rows=[p for p in positions if f"{p['symbol']}|{p['side']}" in state["positions"]]
            owned_rows.sort(key=lambda p:_position_notional(api,p),reverse=True)
            for row in owned_rows:
                if gross<=equity: break
                owned_symbol,owned_side=row["symbol"],row["side"]
                closed=_close(api,owned_symbol,owned_side)
                state["positions"].pop(f"{owned_symbol}|{owned_side}",None)
                save_state(path,state)
                result["closed_positions"].append({"symbol":owned_symbol,"side":owned_side,
                    "exchange_result":closed,"exit_reason":"bot-owned gross exposure exceeded 1x equity"})
                positions=_open_positions(api)
                equity,available=_account_metrics(api,positions)
                gross=_bot_gross_exposure(api,positions,ensemble_state=state)
        weights=_target_weights(scan["active"])
        for symbol,x in sorted(active.items()):
            positions=_open_positions(api)
            same_symbol=[p for p in positions if p["symbol"]==symbol]
            key=f"{symbol}|{x['side']}"
            owned=state["positions"].get(key)
            if same_symbol and owned is None:
                result["not_traded_opportunities"].append({"symbol":symbol,"side":x["side"],
                    "reason":"Existing Supertrend/Bollinger or manual position owns this symbol; cross-strategy entry blocked"})
                continue
            equity,available=_account_metrics(api,positions)
            gross=_bot_gross_exposure(api,positions,ensemble_state=state)
            target=equity*weights[symbol]
            capacity=max(D("0"),equity*MAX_GROSS_LEVERAGE-gross)
            try:
                if same_symbol:
                    if len(same_symbol)!=1 or same_symbol[0]["side"]!=x["side"] or owned is None:
                        result["not_traded_opportunities"].append({"symbol":symbol,"side":x["side"],
                            "reason":"Existing position direction/ownership conflict; no modification"})
                        continue
                    current=same_symbol[0]
                    current_notional=_position_notional(api,current)
                    current_weight=current_notional/equity
                    if current_weight>weights[symbol]*(D("1")+REBALANCE_BUFFER):
                        # No partial-reduce endpoint is used: close is verified flat, then
                        # a smaller position is reopened under the same owner.
                        closed=_close(api,symbol,x["side"])
                        state["positions"].pop(key,None); save_state(path,state)
                        result["closed_positions"].append({"symbol":symbol,"side":x["side"],
                            "exchange_result":closed,"exit_reason":"20% rebalance buffer: position overweight"})
                        positions=_open_positions(api)
                        equity,available=_account_metrics(api,positions)
                        gross=_bot_gross_exposure(api,positions,ensemble_state=state)
                        target=min(MAX_ASSET_WEIGHT,weights[symbol]*(D("1")-REBALANCE_BUFFER))*equity
                        notional=min(target,max(D("0"),equity*MAX_GROSS_LEVERAGE-gross),available*D("0.95"))
                        if notional<=0:
                            result["not_traded_opportunities"].append({"symbol":symbol,"side":x["side"],
                                "reason":"No remaining bot-owned allocation or available account margin after overweight position close"})
                            continue
                        opened=_open(api,state,symbol,x["side"],notional)
                        if opened["executed_quantity"]>0:
                            result["opened_positions"].append(opened); result["entry_orders_sent"]+=1
                            save_state(path,state)
                    elif current_weight<weights[symbol]*(D("1")-REBALANCE_BUFFER):
                        increased_target=weights[symbol]*(D("1")+REBALANCE_BUFFER)*equity
                        delta=min(max(D("0"),increased_target-current_notional),capacity,available*D("0.95"))
                        if delta>0:
                            added=_add_to_owned_position(api,state,symbol,x["side"],delta)
                            if added["executed_quantity"]>0:
                                result.setdefault("rebalanced_positions",[]).append(added)
                                result["entry_orders_sent"]+=1; save_state(path,state)
                    continue
                notional=min(target,capacity,available*D("0.95"))
                if notional<=0:
                    result["not_traded_opportunities"].append({"symbol":symbol,"side":x["side"],
                        "reason":"Bot-owned gross allocation or available account margin exhausted"})
                    continue
                opened=_open(api,state,symbol,x["side"],notional)
                if opened["executed_quantity"]>0:
                    result["opened_positions"].append(opened); result["entry_orders_sent"]+=1
                    save_state(path,state)
                else:
                    result["not_traded_opportunities"].append({"symbol":symbol,"side":x["side"],"reason":"IOC order not filled"})
            except Exception as exc:
                result["not_traded_opportunities"].append({"symbol":symbol,"side":x["side"],
                    "reason":f"{type(exc).__name__}: {str(exc)[:180]}"})
                result["mode"]="ENSEMBLE_EXECUTION_HALTED"
                result["fatal_error"]=f"Execution halted after {symbol}: {type(exc).__name__}: {str(exc)[:180]}"
                save_state(path,state); return result
    state["last_processed_session_ms"]=scan["daily_session_end_ms"]
    save_state(path,state)
    positions=_open_positions(api)
    result["open_position_count"]=len(positions)
    result["strategy_managed_position_count"]=len(state["positions"])
    result["gross_exposure_after_usdt"]=_bot_gross_exposure(api,positions,ensemble_state=state)
    result["account_total_gross_exposure_after_usdt"]=_gross_exposure(api,positions)
    result["mode"]="ENSEMBLE_PORTFOLIO_RECONCILED"
    return result
