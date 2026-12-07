"""Read-only live-readiness preflight for one isolated Toobit strategy account."""
from __future__ import annotations
import json, os, sys, time
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from typing import Any
from toobit.client import ToobitFuturesClient
from toobit.sizing import contract_quantity_rules
from toobit.supertrend_bollinger import UNIVERSE_UNDERLYINGS
D=Decimal
EXPECTED={"ST_BB":{"user_id":"298058271","strategy_id":"supertrend_bollinger"},"DONCHIAN":{"user_id":"129879917","strategy_id":"ensemble_trend_following"},"B_BALANCED":{"user_id":"56479424","strategy_id":"b_balanced_3x"}}
DONCHIAN_UNIVERSE=("BTC","DOGE","ETH","HYPE","LINK","SOL","SUI","VVV","XPL","XRP","ZEC")
B_SYMBOL="BTC-SWAP-USDT"
def dec(value:Any,label:str)->Decimal:
 value=D(str(value))
 if not value.is_finite(): raise ValueError(f"{label} is not finite")
 return value
def underlying(row:dict[str,Any])->str:
 return str(row.get("underlying") or str(row.get("symbol","")).split("-",1)[0]).upper()
def main()->int:
 account=os.environ.get("TOOBIT_ACCOUNT_LABEL","").strip()
 if account not in EXPECTED: raise SystemExit("Unknown TOOBIT_ACCOUNT_LABEL")
 cfg=EXPECTED[account]; strategy_id=os.environ.get("TOOBIT_STRATEGY_ID","").strip()
 if strategy_id!=cfg["strategy_id"]: raise SystemExit(f"Account/strategy mismatch: {account} cannot run {strategy_id!r}")
 key,secret=os.environ.get("TOOBIT_API_KEY"),os.environ.get("TOOBIT_API_SECRET")
 if not key or not secret: raise SystemExit(f"Credentials missing for {account}")
 client=ToobitFuturesClient(api_key=key,api_secret=secret)
 identity=client._request("GET","/api/v2/user/query-api",signed=True); data=identity.get("data") if isinstance(identity,dict) else None
 actual_id=str(data.get("userId","")).strip() if isinstance(data,dict) else ""
 if identity.get("code")!=200 or actual_id!=cfg["user_id"]: raise SystemExit(f"FAIL-CLOSED identity mismatch for {account}: expected {cfg['user_id']}, got {actual_id or 'missing'}")
 balances=client.get_futures_balance(); usdt=[r for r in balances if r.get("coin")=="USDT"]
 if len(usdt)!=1: raise RuntimeError(f"{account}: expected exactly one USDT futures balance row")
 available=dec(usdt[0].get("availableBalance"),"availableBalance")
 if available<0: raise RuntimeError("negative available USDT balance")
 positions=[r for r in client.get_futures_positions() if abs(dec(r.get("position","0"),"position"))>0]
 exchange=client.get_exchange_info()
 contracts={str(r.get("symbol")):r for r in exchange.get("contracts",[]) if isinstance(r,dict) and r.get("status")=="TRADING" and r.get("inverse") is False and r.get("quoteAsset")=="USDT"}
 wanted=set(UNIVERSE_UNDERLYINGS) if account=="ST_BB" else (set(DONCHIAN_UNIVERSE) if account=="DONCHIAN" else {"BTC"})
 selected={s:r for s,r in contracts.items() if underlying(r) in wanted}; missing=sorted(wanted-{underlying(r) for r in selected.values()})
 if missing: raise RuntimeError(f"{account}: missing TRADING USDT linear contracts: {missing}")
 regular=[]; stops=[]; tpsl=[]
 for symbol in sorted(selected):
  regular.extend(client.get_open_regular_orders(symbol)); stops.extend(client.get_open_algo_orders(symbol,stop_category="STOP")); tpsl.extend(client.get_open_algo_orders(symbol,stop_category="STOP_PROFIT_LOSS"))
 leverage_checks=[]; quantity_checks=[]
 if account=="ST_BB":
  for symbol in sorted(selected):
   lev=client.get_account_leverage(symbol)
   symbol_positions=[p for p in positions if p.get("symbol")==symbol]
   symbol_regular=[o for o in regular if o.get("symbol")==symbol]
   symbol_algo=[o for o in stops+tpsl if o.get("symbol")==symbol]
   safe_to_configure=not symbol_positions and not symbol_regular and not symbol_algo
   leverage_checks.append({"symbol":symbol,"current_leverage":int(lev.get("leverage",0)),"current_margin_type":lev.get("marginType"),"required_leverage":1,"required_margin_type":"ISOLATED","already_configured":int(lev.get("leverage",0))==1 and lev.get("marginType")=="ISOLATED","can_configure_before_entry":safe_to_configure,"note":"Live executor sets and reads back 1x ISOLATED before first entry; this preflight makes no setting changes"})
 elif account=="B_BALANCED":
  from toobit.leverage import select_max_leverage
  lev=client.get_account_leverage(B_SYMBOL); mark=client.get_mark_price(B_SYMBOL); contract=client.get_contract(B_SYMBOL)
  minimum,step=contract_quantity_rules(contract); multiplier=dec(contract.get("contractMultiplier"),"contractMultiplier")
  target=available*D("2"); qty=(target/(mark*multiplier)/step).to_integral_value(rounding=ROUND_DOWN)*step; actual=qty*mark*multiplier
  tiers=client.get_leverage_tiers(B_SYMBOL,mark); tier_max=select_max_leverage(B_SYMBOL,target,tiers)
  symbol_clear=not any(p.get("symbol")==B_SYMBOL for p in positions) and not any(o.get("symbol")==B_SYMBOL for o in regular+stops+tpsl)
  leverage_checks.append({"symbol":B_SYMBOL,"current_leverage":int(lev.get("leverage",0)),"margin_type_preserved":lev.get("marginType"),"required_leverage":3,"risk_tier_max_leverage":tier_max,"risk_tier_supports_strategy":tier_max>=3,"can_configure_before_entry":symbol_clear,"note":"Live executor sets and reads back 3x after risk-tier validation; existing margin mode is preserved"})
  quantity_checks.append({"symbol":B_SYMBOL,"available_balance_usdt":str(available),"target_notional_usdt":str(target),"sizing_rule":"2x available USDT; exchange leverage 3x","mark_price":str(mark),"contract_multiplier":str(multiplier),"minimum_quantity":str(minimum),"quantity_step":str(step),"rounded_quantity":str(qty),"actual_notional_usdt":str(actual),"minimum_valid":qty>=minimum,"would_skip_not_upsize":qty<minimum})
 else:
  for symbol in sorted(selected):
   lev=client.get_account_leverage(symbol)
   leverage_checks.append({"symbol":symbol,"current_leverage":int(lev.get("leverage",0)),"margin_type_preserved":lev.get("marginType"),"strategy_leverage_rule":"1x gross notional exposure; preserve exchange leverage and margin mode","matches_strategy":True})
 if account=="ST_BB":
  from toobit.scan import run_scan
  scan=run_scan(client); signal={"daily_session_end_ms":scan["daily_session_end_ms"],"analyzed_contracts":scan["analyzed_contracts"],"active_long_symbols":sorted(x["symbol"] for x in scan["all_signal_candidates"])}
 elif account=="DONCHIAN":
  from toobit.ensemble_trend_following import run_scan
  scan=run_scan(client); signal={"daily_session_end_ms":scan["daily_session_end_ms"],"analyzed_contracts":len(scan["signals"]),"active_signals":[{"symbol":x["symbol"],"side":x["side"],"score":x["score"]} for x in scan["active"]]}
 else:
  from toobit.b_balanced_3x import _closed_bars, SYMBOL
  server,bars=_closed_bars(client); signal={"symbol":SYMBOL,"interval":"1h","server_time_ms":server,"completed_bars_available":len(bars),"latest_closed_bar":bars[-1].timestamp.isoformat()}
 blockers=[]
 if positions: blockers.append("Pre-existing positions detected; ownership/state reconciliation required")
 if regular: blockers.append("Pre-existing regular orders detected; ownership reconciliation required")
 if stops or tpsl: blockers.append("Pre-existing conditional orders detected; ownership reconciliation required")
 if account=="ST_BB" and any(not x["can_configure_before_entry"] for x in leverage_checks): blockers.append("ST_BB has contract activity that prevents safe 1x ISOLATED setup")
 if account=="B_BALANCED" and any(not x["risk_tier_supports_strategy"] or not x["can_configure_before_entry"] for x in leverage_checks): blockers.append("B_BALANCED risk tier does not permit 3x or BTC activity prevents safe leverage setup")
 if any(not x.get("minimum_valid",True) for x in quantity_checks): blockers.append("B_BALANCED quantity below Toobit minimum; skip, never upsize")
 report={"account":account,"user_id":actual_id,"strategy_id":strategy_id,"mode":"READ_ONLY_LIVE_PREFLIGHT","live_orders_allowed":False,"orders_submitted":0,"orders_cancelled":0,"positions_modified":0,"available_balance_usdt":str(available),"open_positions":positions,"open_regular_order_count":len(regular),"open_stop_order_count":len(stops),"open_tp_sl_order_count":len(tpsl),"contract_count":len(selected),"missing_contracts":missing,"leverage_checks":leverage_checks,"quantity_checks":quantity_checks,"signal_data_check":signal,"blockers":blockers,"ready_for_live_code_review":not blockers,"completed_at_utc":time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime())}
 out=Path(os.environ.get("TOOBIT_PREFLIGHT_REPORT_PATH",f"reports/preflight-{account.lower()}.json")); out.parent.mkdir(parents=True,exist_ok=True); out.write_text(json.dumps(report,indent=2,sort_keys=True),encoding="utf-8")
 print(json.dumps(report,indent=2,sort_keys=True))
 with open(os.environ.get("GITHUB_STEP_SUMMARY","/dev/null"),"a",encoding="utf-8") as f:
  f.write(f"## {account} / {strategy_id}\n\n- User ID: {actual_id}\n- Available USDT: {available}\n- Open positions: {len(positions)}; regular orders: {len(regular)}; STOP: {len(stops)}; TP/SL: {len(tpsl)}\n- Signal data: {json.dumps(signal,sort_keys=True)}\n- Live orders submitted: 0\n- Ready for live code review: {not blockers}\n")
  if blockers: f.write("\n### Blockers\n"+"\n".join(f"- {x}" for x in blockers)+"\n")
 return 0
if __name__=="__main__": sys.exit(main())
