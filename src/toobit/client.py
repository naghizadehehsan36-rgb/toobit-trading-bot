"""Toobit USDT-M Futures API client.

Supports public market data, authenticated account reads, IOC entry orders,
Mark Price stop management, and stop-preserving close-side IOC recovery.
The scanner remains read-only and does not invoke entry execution. All account
mutations require explicit workflow/code gates and must be separately approved.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from decimal import Decimal, ROUND_DOWN, ROUND_UP, ROUND_FLOOR, ROUND_CEILING

from .leverage import (
    MAX_BOT_LEVERAGE, MIN_BOT_LEVERAGE, select_bot_leverage,
    select_max_leverage, tiers_from_risk_limits,
)
from .sizing import PositionPlan, calculate_position_plan, contract_quantity_rules
from .execution_guard import build_ioc_limit_plan
from .risk import stop_price_from_entry
from .position_state import create_position_state, save_position_state
from .daily_risk import DEFAULT_DAILY_LOSS_LIMIT, daily_loss_limit_hit, new_daily_state, update_daily_snapshot, utc_day_key


class ToobitAPIError(RuntimeError):
    """Raised when Toobit returns an error or an unexpected response."""


class ToobitFuturesClient:
    BASE_URL = "https://api.toobit.com"

    def __init__(self, api_key: str | None = None, api_secret: str | None = None, timeout: float = 10.0) -> None:
        self.api_key = api_key or os.getenv("TOOBIT_API_KEY")
        self.api_secret = api_secret or os.getenv("TOOBIT_API_SECRET")
        self.timeout = timeout

    def _request(self, method: str, path: str, params: dict[str, Any] | None = None, *, signed: bool = False) -> Any:
        params = dict(params or {})
        headers = {"Accept": "application/json"}
        if signed:
            if not self.api_key or not self.api_secret:
                raise ToobitAPIError("TOOBIT_API_KEY and TOOBIT_API_SECRET are required for signed requests")
            params["timestamp"] = int(time.time() * 1000)
            params["recvWindow"] = 5000
            payload = urlencode(params)
            signature = hmac.new(self.api_secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
            query = f"{payload}&signature={signature}"
            headers["X-BB-APIKEY"] = self.api_key
        else:
            query = urlencode(params)
        url = f"{self.BASE_URL}{path}" + (f"?{query}" if query else "")
        request = Request(url, headers=headers, method=method)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8")
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise ToobitAPIError(f"Toobit HTTP {exc.code}: {detail}") from exc
        except (URLError, TimeoutError) as exc:
            raise ToobitAPIError(f"Toobit network error: {exc}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ToobitAPIError("Toobit returned invalid JSON") from exc
        if isinstance(data, dict) and "code" in data and data.get("code") != 200:
            raise ToobitAPIError(f"Toobit API error {data.get('code')}: {data.get('msg')}")
        return data

    def get_exchange_info(self) -> dict[str, Any]:
        data = self._request("GET", "/api/v1/exchangeInfo")
        if not isinstance(data, dict) or not isinstance(data.get("contracts"), list):
            raise ToobitAPIError("Unexpected exchangeInfo response: contracts list missing")
        return data

    def get_contract(self, symbol: str) -> dict[str, Any]:
        if not symbol or not symbol.strip():
            raise ValueError("symbol is required")
        for contract in self.get_exchange_info()["contracts"]:
            if contract.get("symbol") == symbol:
                if contract.get("status") != "TRADING":
                    raise ToobitAPIError(f"{symbol} is not currently in TRADING status")
                if contract.get("inverse") is True:
                    raise ToobitAPIError("Only USDT-margined linear contracts are supported by this client")
                return contract
        raise ToobitAPIError(f"Futures contract not found: {symbol}")

    def get_futures_balance(self) -> list[dict[str, Any]]:
        """Read the authenticated USDT-M futures wallet balance (no trading action)."""
        data = self._request("GET", "/api/v1/futures/balance", signed=True)
        if not isinstance(data, list):
            raise ToobitAPIError("Unexpected futures balance response: expected a list")
        for row in data:
            if not isinstance(row, dict) or "coin" not in row:
                raise ToobitAPIError("Malformed futures balance row")
        return data

    def get_futures_positions(self, symbol: str | None = None, side: str | None = None) -> list[dict[str, Any]]:
        """Read current USDT-M positions; this endpoint does not place orders."""
        params: dict[str, Any] = {}
        if symbol is not None:
            if not symbol.strip():
                raise ValueError("symbol cannot be blank")
            params["symbol"] = symbol
        if side is not None:
            normalized_side = side.upper()
            if normalized_side not in {"LONG", "SHORT"}:
                raise ValueError("side must be LONG or SHORT")
            params["side"] = normalized_side
        data = self._request("GET", "/api/v1/futures/positions", params, signed=True)
        if not isinstance(data, list):
            raise ToobitAPIError("Unexpected futures positions response: expected a list")
        required = {"symbol", "side", "position", "available", "avgPrice", "leverage", "marginType"}
        for row in data:
            if not isinstance(row, dict) or not required.issubset(row):
                raise ToobitAPIError("Malformed futures position row")
            if row["side"] not in {"LONG", "SHORT"}:
                raise ToobitAPIError("Unexpected position side in futures positions response")
        return data

    def get_account_leverage(self, symbol: str) -> dict[str, Any]:
        """Read configured leverage and margin mode for one contract."""
        data = self._request(
            "GET", "/api/v1/futures/accountLeverage", {"symbol": symbol}, signed=True
        )
        if not isinstance(data, list):
            raise ToobitAPIError("Unexpected accountLeverage response")
        rows = [row for row in data if isinstance(row, dict) and row.get("symbolId") == symbol]
        if len(rows) != 1 or "leverage" not in rows[0] or "marginType" not in rows[0]:
            raise ToobitAPIError(f"Missing or ambiguous account leverage data for {symbol}")
        return rows[0]

    def _assert_no_open_contract_activity(self, symbol: str) -> None:
        """Fail closed before changing contract settings when this contract is active."""
        positions = self.get_futures_positions(symbol=symbol)
        if any(
            row.get("symbol") == symbol
            and abs(Decimal(str(row.get("position", "0")))) > 0
            for row in positions
        ):
            raise ToobitAPIError(
                f"Cannot change margin/leverage for {symbol}: an open position exists"
            )
        regular = self.get_open_regular_orders(symbol)
        if len(regular) >= 1000:
            raise ToobitAPIError(
                f"Cannot verify {symbol} is clear: open-order response reached page limit"
            )
        if regular:
            raise ToobitAPIError(
                f"Cannot change margin/leverage for {symbol}: open regular orders exist"
            )
        for category in ("STOP", "STOP_PROFIT_LOSS"):
            if self.get_open_algo_orders(symbol, stop_category=category):
                raise ToobitAPIError(
                    f"Cannot change margin/leverage for {symbol}: active {category} orders exist"
                )

    def ensure_isolated_margin(self, symbol: str) -> dict[str, Any]:
        """Switch an inactive contract to ISOLATED and verify the exchange read-back."""
        if not symbol or not symbol.strip():
            raise ValueError("symbol is required")
        account = self.get_account_leverage(symbol)
        mode = account.get("marginType")
        if mode == "ISOLATED":
            return {"changed": False, "confirmed": account}
        if mode != "CROSS":
            raise ToobitAPIError(
                f"Unknown margin mode for {symbol}: {mode!r}; refusing live execution"
            )
        # Never cancel user orders or switch mode while the contract is active.
        self._assert_no_open_contract_activity(symbol)
        response = self._request(
            "POST", "/api/v1/futures/marginType",
            {"symbol": symbol, "marginType": "ISOLATED"}, signed=True,
        )
        if (
            not isinstance(response, dict)
            or response.get("symbolId") != symbol
            or response.get("marginType") != "ISOLATED"
        ):
            raise ToobitAPIError(
                "Toobit did not confirm the requested ISOLATED margin-mode change"
            )
        confirmed = self.get_account_leverage(symbol)
        if confirmed.get("marginType") != "ISOLATED":
            raise ToobitAPIError(
                "Margin-mode change was not confirmed by accountLeverage read-back"
            )
        return {"changed": True, "exchangeResponse": response, "confirmed": confirmed}

    def configure_leverage_for_plan(self, symbol: str, plan: PositionPlan) -> dict[str, Any]:
        """Safely ensure isolated mode, then apply only tier-permitted leverage."""
        if not isinstance(plan, PositionPlan):
            raise TypeError("plan must be a PositionPlan")
        self._assert_no_open_contract_activity(symbol)
        margin_mode = self.ensure_isolated_margin(symbol)
        mark_price = self.get_mark_price(symbol)
        tiers = self.get_leverage_tiers(symbol, mark_price)
        allowed = select_max_leverage(symbol, plan.notional_usdt, tiers)
        policy_leverage = select_bot_leverage(symbol, plan.notional_usdt, tiers)
        if plan.leverage != policy_leverage:
            raise ToobitAPIError(
                f"Planned leverage {plan.leverage}x does not match the policy-selected "
                f"{policy_leverage}x for {symbol} (risk-tier maximum {allowed}x; "
                f"bot range {MIN_BOT_LEVERAGE}x-{MAX_BOT_LEVERAGE}x)"
            )
        changed = self.set_leverage(symbol, plan.leverage)
        confirmed = self.get_account_leverage(symbol)
        if int(confirmed["leverage"]) != plan.leverage or confirmed["marginType"] != "ISOLATED":
            raise ToobitAPIError("Leverage or isolated margin mode read-back did not match the plan")
        return {
            "configured": changed, "confirmed": confirmed,
            "tierMaximum": allowed,
            "policySelectedLeverage": policy_leverage,
            "policyMinimumLeverage": MIN_BOT_LEVERAGE,
            "policyMaximumLeverage": MAX_BOT_LEVERAGE,
            "marginMode": margin_mode,
        }

    def get_mark_price(self, symbol: str) -> Decimal:
        if not symbol or not symbol.strip():
            raise ValueError("symbol is required")
        data = self._request("GET", "/quote/v1/markPrice", {"symbol": symbol})
        if not isinstance(data, dict) or data.get("symbolId") != symbol or "price" not in data:
            raise ToobitAPIError("Unexpected Mark Price response")
        try:
            price = Decimal(str(data["price"]))
        except Exception as exc:
            raise ToobitAPIError("Invalid Mark Price value") from exc
        if not price.is_finite() or price <= 0:
            raise ToobitAPIError("Mark Price must be finite and positive")
        return price

    def build_position_plan(
        self,
        symbol: str,
        risk_budget_usdt: str | int | float,
        *,
        max_margin_fraction: str | int | float,
    ):
        """Build a read-only risk-sized plan from current Toobit market/account data."""
        contract = self.get_contract(symbol)
        mark_price = self.get_mark_price(symbol)
        balances = self.get_futures_balance()
        usdt_rows = [row for row in balances if row.get("coin") == "USDT"]
        if len(usdt_rows) != 1 or "availableBalance" not in usdt_rows[0]:
            raise ToobitAPIError("USDT available Futures balance missing or ambiguous")
        try:
            available = Decimal(str(usdt_rows[0]["availableBalance"]))
            multiplier = Decimal(str(contract["contractMultiplier"]))
            minimum_quantity, quantity_step = contract_quantity_rules(contract)
            tiers = self.get_leverage_tiers(symbol, mark_price)
            return calculate_position_plan(
                symbol=symbol,
                risk_budget_usdt=risk_budget_usdt,
                available_margin_usdt=available,
                max_margin_fraction=max_margin_fraction,
                entry_price=mark_price,
                contract_multiplier=multiplier,
                quantity_step=quantity_step,
                minimum_quantity=minimum_quantity,
                leverage_tiers=tiers,
            )
        except (KeyError, ValueError, ArithmeticError) as exc:
            raise ToobitAPIError(f"Cannot build a safe position plan for {symbol}: {exc}") from exc

    def get_leverage_tiers(self, symbol: str, mark_price: str | int | float):
        """Return current quote-notional leverage tiers for a linear contract."""
        contract = self.get_contract(symbol)
        multiplier = contract.get("contractMultiplier")
        if multiplier is None:
            raise ToobitAPIError(f"contractMultiplier missing for {symbol}; refusing leverage sizing")
        raw_tiers = self.get_risk_limits(symbol)
        try:
            return tiers_from_risk_limits(raw_tiers, multiplier, mark_price)
        except ValueError as exc:
            raise ToobitAPIError(f"Cannot normalize risk tiers for {symbol}: {exc}") from exc

    def get_open_algo_orders(
        self, symbol: str | None = None, *, stop_category: str = "STOP_PROFIT_LOSS"
    ) -> list[dict[str, Any]]:
        """Read effective, untriggered Futures plan/TP-SL orders."""
        if stop_category not in {"STOP", "STOP_PROFIT_LOSS"}:
            raise ValueError("stop_category must be STOP or STOP_PROFIT_LOSS")
        params: dict[str, Any] = {"stopCategory": stop_category}
        if symbol is not None:
            if not symbol.strip():
                raise ValueError("symbol cannot be blank")
            params["symbol"] = symbol
        data = self._request("GET", "/api/v2/futures/open-algo-orders", params, signed=True)
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            raise ToobitAPIError("Unexpected open-algo-orders response: data list missing")
        if any(not isinstance(row, dict) for row in data["data"]):
            raise ToobitAPIError("Malformed open algo-order row")
        return data["data"]

    def set_position_stop_loss(
        self,
        symbol: str,
        side: str,
        stop_price: str | int | float,
        *,
        trigger_by: str = "MARK_PRICE",
    ) -> dict[str, Any]:
        """Set an exchange-side stop for an existing position.

        This is a live account mutation; it never opens or closes positions.
        It requires an isolated position, a correctly sided Mark Price trigger,
        and verifies the effective full-position TP/SL order by read-back.
        """
        if not symbol or not symbol.strip():
            raise ValueError("symbol is required")
        normalized_side = side.upper() if isinstance(side, str) else ""
        if normalized_side not in {"LONG", "SHORT"}:
            raise ValueError("side must be LONG or SHORT")
        normalized_trigger = trigger_by.upper()
        if normalized_trigger != "MARK_PRICE":
            raise ValueError("Only MARK_PRICE triggers are allowed by this bot")
        try:
            price = Decimal(str(stop_price))
        except Exception as exc:
            raise ValueError("stop_price must be a positive number") from exc
        if not price.is_finite() or price <= 0:
            raise ValueError("stop_price must be a finite positive number")

        positions = self.get_futures_positions(symbol=symbol, side=normalized_side)
        matching = [
            row for row in positions
            if row.get("symbol") == symbol
            and row.get("side") == normalized_side
            and float(row.get("position", 0) or 0) > 0
        ]
        if len(matching) != 1:
            raise ToobitAPIError(
                f"Expected exactly one open {normalized_side} position for {symbol}; refusing to set stop"
            )
        position = matching[0]
        if position.get("marginType") != "ISOLATED":
            raise ToobitAPIError("Refusing stop workflow: the position is not in ISOLATED margin mode")
        position_quantity = Decimal(str(position["position"]))
        current_mark = self.get_mark_price(symbol)
        if (normalized_side == "LONG" and price >= current_mark) or (
            normalized_side == "SHORT" and price <= current_mark
        ):
            raise ValueError("Stop price is on the wrong side of current Mark Price; refusing immediate-trigger risk")

        # The trading-stop endpoint applies the stop to the whole position
        # when slSize=0. A network timeout can occur after Toobit accepted it,
        # so always reconcile exchange state before deciding the submission failed.
        submission_error = None
        result = None
        try:
            result = self._request(
                "POST",
                "/api/v1/futures/position/trading-stop",
                {
                    "symbol": symbol,
                    "side": normalized_side,
                    "stopLoss": str(price),
                    "slTriggerBy": "MARK_PRICE",
                    "slSize": "0",
                },
                signed=True,
            )
        except Exception as exc:
            submission_error = exc

        verified = []
        last_read_error = None
        for attempt in range(5):
            try:
                open_orders = self.get_open_algo_orders(symbol, stop_category="STOP_PROFIT_LOSS")
                verified = []
                for order in open_orders:
                    if (
                        order.get("symbol") == symbol
                        and order.get("positionSide") == normalized_side
                        and order.get("stopOrderType") == "STOP_LOSS"
                        and order.get("stopType", "FIXED_STOP") == "FIXED_STOP"
                        and order.get("status") == "ORDER_NEW"
                        and order.get("triggerBy") == "MARK_PRICE"
                        and Decimal(str(order.get("stopPrice", "0"))) == price
                    ):
                        try:
                            configured_qty = Decimal(str(order.get("origQty", "0")))
                        except Exception:
                            continue
                        # Toobit represents a full-position trading-stop with
                        # origQty=0; otherwise require explicit full coverage.
                        if configured_qty == 0 or configured_qty >= position_quantity:
                            verified.append(order)
                if len(verified) == 1:
                    break
            except Exception as exc:
                last_read_error = exc
            if attempt < 4:
                time.sleep(0.2)

        if len(verified) != 1:
            raise ToobitAPIError(
                "Stop submission could not be verified as exactly one active, full-position "
                f"Mark Price stop; submission_error={submission_error}; read_error={last_read_error}"
            )
        if isinstance(result, dict):
            if result.get("symbol") != symbol or result.get("side") != normalized_side:
                raise ToobitAPIError("Toobit trading-stop response identity mismatch")
            try:
                response_stop = Decimal(str(result.get("stopLoss", "")))
            except Exception:
                response_stop = None
            if response_stop is not None and response_stop != price:
                raise ToobitAPIError("Toobit response stop price differs from the verified active stop")
            if result.get("slTriggerBy") not in (None, "MARK_PRICE"):
                raise ToobitAPIError("Toobit response does not confirm MARK_PRICE stop triggering")
        return {
            "exchangeResponse": result,
            "verifiedOrder": verified[0],
            "verified": True,
            "submissionError": str(submission_error) if submission_error else None,
        }

    def set_position_take_profit(
        self, symbol: str, side: str, take_profit_price: str | int | float,
        *, trigger_by: str = "MARK_PRICE",
    ) -> dict[str, Any]:
        """Set and verify a full-position exchange-side fixed take-profit."""
        if not symbol or not symbol.strip():
            raise ValueError("symbol is required")
        normalized_side = side.upper() if isinstance(side, str) else ""
        if normalized_side not in {"LONG", "SHORT"}:
            raise ValueError("side must be LONG or SHORT")
        if trigger_by.upper() != "MARK_PRICE":
            raise ValueError("Only MARK_PRICE take-profit triggers are allowed")
        price = Decimal(str(take_profit_price))
        if not price.is_finite() or price <= 0:
            raise ValueError("take_profit_price must be finite and positive")
        positions = self.get_futures_positions(symbol=symbol, side=normalized_side)
        matching = [
            row for row in positions
            if row.get("symbol") == symbol and row.get("side") == normalized_side
            and Decimal(str(row.get("position", "0"))) > 0
        ]
        if len(matching) != 1:
            raise ToobitAPIError(f"Expected exactly one open {normalized_side} position for {symbol}")
        position = matching[0]
        if position.get("marginType") != "ISOLATED":
            raise ToobitAPIError("Take-profit workflow requires ISOLATED margin")
        quantity = Decimal(str(position["position"]))
        mark = self.get_mark_price(symbol)
        if (normalized_side == "LONG" and price <= mark) or (normalized_side == "SHORT" and price >= mark):
            raise ValueError("Take-profit price is already crossed; refusing immediate-trigger ambiguity")
        result = self._request(
            "POST", "/api/v1/futures/position/trading-stop",
            {"symbol": symbol, "side": normalized_side, "takeProfit": str(price),
             "tpTriggerBy": "MARK_PRICE", "tpSize": "0"},
            signed=True,
        )
        if not isinstance(result, dict) or result.get("symbol") != symbol or result.get("side") != normalized_side:
            raise ToobitAPIError("Toobit response does not match the requested take-profit position")
        if Decimal(str(result.get("takeProfit", "0"))) != price or result.get("tpTriggerBy") != "MARK_PRICE":
            raise ToobitAPIError("Toobit response does not confirm the requested Mark Price take-profit")
        open_orders = self.get_open_algo_orders(symbol, stop_category="STOP_PROFIT_LOSS")
        verified = []
        for order in open_orders:
            if (
                order.get("symbol") == symbol and order.get("positionSide") == normalized_side
                and order.get("stopOrderType") == "TAKE_PROFIT"
                and order.get("stopType", "FIXED_STOP") == "FIXED_STOP"
                and order.get("status") == "ORDER_NEW"
                and order.get("triggerBy") == "MARK_PRICE"
                and Decimal(str(order.get("stopPrice", "0"))) == price
            ):
                try:
                    configured_qty = Decimal(str(order.get("origQty", "0")))
                except Exception:
                    continue
                if configured_qty == 0 or configured_qty >= quantity:
                    verified.append(order)
        if len(verified) != 1:
            raise ToobitAPIError(
                "TP POST returned, but exactly one active Mark Price take-profit covering the full position "
                "could not be verified"
            )
        return {"exchangeResponse": result, "verifiedOrder": verified[0], "verified": True}

    def set_position_exit_orders(
        self, symbol: str, side: str,
        stop_loss_price: str | int | float,
        take_profit_price: str | int | float,
        *, trigger_by: str = "MARK_PRICE",
    ) -> dict[str, Any]:
        """Set and verify full-position Mark Price stop-loss and take-profit together."""
        if not symbol or not symbol.strip():
            raise ValueError("symbol is required")
        normalized_side = side.upper() if isinstance(side, str) else ""
        if normalized_side not in {"LONG", "SHORT"}:
            raise ValueError("side must be LONG or SHORT")
        if trigger_by.upper() != "MARK_PRICE":
            raise ValueError("Only MARK_PRICE exit triggers are allowed")
        stop_price = Decimal(str(stop_loss_price))
        target_price = Decimal(str(take_profit_price))
        if (not stop_price.is_finite() or stop_price <= 0
                or not target_price.is_finite() or target_price <= 0):
            raise ValueError("exit prices must be finite and positive")

        positions = self.get_futures_positions(symbol=symbol, side=normalized_side)
        matching = [
            row for row in positions
            if row.get("symbol") == symbol and row.get("side") == normalized_side
            and Decimal(str(row.get("position", "0"))) > 0
        ]
        if len(matching) != 1:
            raise ToobitAPIError(f"Expected exactly one open {normalized_side} position for {symbol}")
        position = matching[0]
        if position.get("marginType") != "ISOLATED":
            raise ToobitAPIError("Protective exits require ISOLATED margin")
        quantity = Decimal(str(position["position"]))
        mark = self.get_mark_price(symbol)
        if normalized_side == "LONG":
            if not stop_price < mark < target_price:
                raise ValueError("LONG exits must satisfy stop-loss < Mark Price < take-profit")
        else:
            if not target_price < mark < stop_price:
                raise ValueError("SHORT exits must satisfy take-profit < Mark Price < stop-loss")

        # Toobit supports both fixed TP and SL in one trading-stop request.
        response = self._request(
            "POST", "/api/v1/futures/position/trading-stop",
            {
                "symbol": symbol, "side": normalized_side,
                "stopLoss": str(stop_price), "slTriggerBy": "MARK_PRICE", "slSize": "0",
                "takeProfit": str(target_price), "tpTriggerBy": "MARK_PRICE", "tpSize": "0",
            },
            signed=True,
        )
        if not isinstance(response, dict) or response.get("symbol") != symbol or response.get("side") != normalized_side:
            raise ToobitAPIError("Toobit response does not match the requested position")
        if (Decimal(str(response.get("stopLoss", "0"))) != stop_price
                or response.get("slTriggerBy") != "MARK_PRICE"
                or Decimal(str(response.get("takeProfit", "0"))) != target_price
                or response.get("tpTriggerBy") != "MARK_PRICE"):
            raise ToobitAPIError("Toobit response does not confirm both requested Mark Price exits")

        orders = self.get_open_algo_orders(symbol, stop_category="STOP_PROFIT_LOSS")
        verified = {"STOP_LOSS": [], "TAKE_PROFIT": []}
        for order in orders:
            if (order.get("symbol") != symbol or order.get("positionSide") != normalized_side
                    or order.get("stopType", "FIXED_STOP") != "FIXED_STOP"
                    or order.get("status") != "ORDER_NEW" or order.get("triggerBy") != "MARK_PRICE"):
                continue
            order_type = order.get("stopOrderType")
            if order_type not in verified:
                continue
            try:
                price = Decimal(str(order.get("stopPrice", "0")))
                qty = Decimal(str(order.get("origQty", "0")))
            except Exception:
                continue
            expected = stop_price if order_type == "STOP_LOSS" else target_price
            if price == expected and (qty == 0 or qty >= quantity):
                verified[order_type].append(order)
        if len(verified["STOP_LOSS"]) != 1 or len(verified["TAKE_PROFIT"]) != 1:
            raise ToobitAPIError(
                "Trading-stop response received, but exactly one full-position Mark Price "
                "stop-loss and take-profit could not both be verified"
            )
        return {
            "exchangeResponse": response,
            "verifiedStopLoss": verified["STOP_LOSS"][0],
            "verifiedTakeProfit": verified["TAKE_PROFIT"][0],
            "verified": True,
        }

    def cancel_position_stop_losses(self, symbol: str, side: str) -> dict[str, Any]:
        """Cancel active stop-loss algo orders for a verified bot-managed position."""
        normalized_side = side.upper() if isinstance(side, str) else ""
        if normalized_side not in {"LONG", "SHORT"} or not symbol:
            raise ValueError("valid symbol and LONG/SHORT side are required")
        positions = self.get_futures_positions(symbol=symbol, side=normalized_side)
        if not any(row.get("symbol") == symbol and row.get("side") == normalized_side
                   and Decimal(str(row.get("position", "0"))) > 0 for row in positions):
            raise ToobitAPIError("Cannot remove stop-loss orders unless the matching position is open")
        orders = self.get_open_algo_orders(symbol, stop_category="STOP_PROFIT_LOSS")
        stops = [row for row in orders if row.get("symbol") == symbol
                 and row.get("positionSide") == normalized_side
                 and row.get("stopOrderType") == "STOP_LOSS"
                 and row.get("status") == "ORDER_NEW"]
        canceled = []
        for order in stops:
            order_id = order.get("orderId")
            if not order_id:
                raise ToobitAPIError("Active stop-loss has no orderId; refusing unverified cancellation")
            response = self._request("DELETE", "/api/v2/futures/algo-order",
                                     {"orderId": order_id, "category": "USDT"}, signed=True)
            if not isinstance(response, dict) or not isinstance(response.get("data"), dict):
                raise ToobitAPIError("Unexpected stop-loss cancellation response")
            if response["data"].get("status") != "ORDER_CANCELED":
                raise ToobitAPIError("Stop-loss cancellation was not confirmed")
            canceled.append(str(order_id))
        remaining = [row for row in self.get_open_algo_orders(symbol, stop_category="STOP_PROFIT_LOSS")
                     if row.get("symbol") == symbol and row.get("positionSide") == normalized_side
                     and row.get("stopOrderType") == "STOP_LOSS" and row.get("status") == "ORDER_NEW"]
        if remaining:
            raise ToobitAPIError("One or more active stop-loss orders remain after cancellation")
        return {"canceled_stop_loss_order_ids": canceled, "stop_loss_active": False}

    def cancel_position_exit_orders(self, symbol: str, side: str) -> dict[str, Any]:
        """Cancel obsolete TP/SL orders only after the position is confirmed flat."""
        normalized_side = side.upper() if isinstance(side, str) else ""
        if normalized_side not in {"LONG", "SHORT"} or not symbol:
            raise ValueError("valid symbol and LONG/SHORT side are required")
        positions = self.get_futures_positions(symbol=symbol, side=normalized_side)
        if any(row.get("symbol") == symbol and row.get("side") == normalized_side
               and Decimal(str(row.get("position", "0"))) > 0 for row in positions):
            raise ToobitAPIError("Exit-order cleanup requires the position to be confirmed flat")
        orders = self.get_open_algo_orders(symbol, stop_category="STOP_PROFIT_LOSS")
        matching = [row for row in orders if row.get("symbol") == symbol
                    and row.get("positionSide") == normalized_side
                    and row.get("status") == "ORDER_NEW"
                    and row.get("stopOrderType") in {"TAKE_PROFIT", "STOP_LOSS"}]
        canceled = []
        for order in matching:
            order_id = order.get("orderId")
            if not order_id:
                raise ToobitAPIError("Flat position has an exit order without orderId; manual cleanup required")
            response = self._request("DELETE", "/api/v2/futures/algo-order",
                                     {"orderId": order_id, "category": "USDT"}, signed=True)
            if not isinstance(response, dict) or not isinstance(response.get("data"), dict):
                raise ToobitAPIError("Unexpected exit-order cancellation response")
            if response["data"].get("status") != "ORDER_CANCELED":
                raise ToobitAPIError("Exit-order cancellation was not confirmed")
            canceled.append(str(order_id))
        remaining = [row for row in self.get_open_algo_orders(symbol, stop_category="STOP_PROFIT_LOSS")
                     if row.get("symbol") == symbol and row.get("positionSide") == normalized_side
                     and row.get("status") == "ORDER_NEW"
                     and row.get("stopOrderType") in {"TAKE_PROFIT", "STOP_LOSS"}]
        if remaining:
            raise ToobitAPIError("Active TP/SL orders remain after flat-position cleanup")
        return {"canceled_exit_order_ids": canceled, "exit_orders_active": False}

    def get_risk_limits(self, symbol: str) -> list[dict[str, Any]]:
        """Accept Toobit's quantity-based and value-based tier response schemas."""
        self.get_contract(symbol)
        data = self._request("GET", "/api/v1/futures/riskLimits", {"symbol": symbol})
        if not isinstance(data, list) or not data:
            raise ToobitAPIError(f"No risk-limit tiers returned for {symbol}; refusing to guess leverage")
        tiers: list[dict[str, Any]] = []
        boundary_schema: str | None = None
        for row in data:
            try:
                level = int(row["level"])
                max_leverage = int(row["maxLeverage"])
                has_quantity = row.get("quantity") is not None
                has_value = row.get("value") is not None
                if has_quantity == has_value:
                    raise ValueError("exactly one of quantity or value is required")
                schema = "quantity" if has_quantity else "value"
                if boundary_schema is not None and schema != boundary_schema:
                    raise ValueError("mixed quantity/value tier boundaries")
                boundary_schema = schema
                boundary = str(row["quantity"] if has_quantity else row["value"])
                initial_margin = str(row["initialMargin"])
                maintenance_margin = str(row["maintainMargin"])
                numeric = [Decimal(boundary), Decimal(initial_margin), Decimal(maintenance_margin)]
            except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
                raise ToobitAPIError(f"Malformed risk tier for {symbol}: {row!r}") from exc
            if (
                level < 1 or max_leverage < 1
                or any(not value.is_finite() for value in numeric)
                or numeric[0] <= 0 or numeric[1] <= 0 or numeric[2] < 0
            ):
                raise ToobitAPIError(f"Invalid risk tier for {symbol}: {row!r}")
            tiers.append({
                "level": level, schema: boundary, "maxLeverage": max_leverage,
                "initialMargin": initial_margin, "maintainMargin": maintenance_margin,
            })
        tiers.sort(key=lambda tier: tier["level"])
        if any(tiers[i]["level"] != tiers[i - 1]["level"] + 1 for i in range(1, len(tiers))):
            raise ToobitAPIError(f"Risk tier levels are not consecutive for {symbol}")
        return tiers
    def set_leverage(self, symbol: str, leverage: int) -> dict[str, Any]:
        if not isinstance(leverage, int) or leverage < 1:
            raise ValueError("leverage must be a positive integer")
        self.get_contract(symbol)
        result = self._request("POST", "/api/v2/futures/leverage", {"symbol": symbol, "leverage": str(leverage), "category": "USDT"}, signed=True)
        if not isinstance(result, dict) or not isinstance(result.get("data"), dict):
            raise ToobitAPIError("Unexpected leverage-change response")
        data = result["data"]
        if data.get("symbolId") != symbol or int(data.get("leverage", 0)) != leverage:
            raise ToobitAPIError("Toobit did not confirm the requested leverage")
        return data

    def configure_strategy_leverage(
        self, symbol: str, leverage: int, position_notional: Decimal | str | int | float
    ) -> dict[str, Any]:
        """Apply and verify a strategy's exact leverage without importing bot-wide caps."""
        if not isinstance(leverage, int) or leverage < 1:
            raise ValueError("strategy leverage must be a positive integer")
        notional = Decimal(str(position_notional))
        if not notional.is_finite() or notional <= 0:
            raise ValueError("strategy position notional must be positive")
        contract = self.get_contract(symbol)
        if contract.get("quoteAsset") != "USDT" or contract.get("inverse") is True:
            raise ToobitAPIError("B_balanced_3x requires a linear USDT-margined contract")
        mark = self.get_mark_price(symbol)
        tiers = tiers_from_risk_limits(
            self.get_risk_limits(symbol), contract["contractMultiplier"], mark
        )
        tier_maximum = select_max_leverage(symbol, notional, tiers)
        if tier_maximum < leverage:
            raise ToobitAPIError(
                f"{symbol} risk tier permits {tier_maximum}x, below this strategy's required {leverage}x"
            )
        current = self.get_account_leverage(symbol)
        if int(current.get("leverage", 0)) != leverage:
            self._assert_no_open_contract_activity(symbol)
            self.set_leverage(symbol, leverage)
        confirmed = self.get_account_leverage(symbol)
        if int(confirmed.get("leverage", 0)) != leverage:
            raise ToobitAPIError(
                f"{symbol} exact strategy leverage {leverage}x was not confirmed by read-back"
            )
        return {
            "symbol": symbol, "configured_leverage": leverage,
            "tier_maximum": tier_maximum, "confirmed": confirmed,
            "margin_mode_preserved": confirmed.get("marginType"),
        }

    def place_b_balanced_market_entry(
        self, symbol: str, quantity: Decimal | str | int | float
    ) -> dict[str, Any]:
        """Place one source-style MARKET long entry and reconcile by client order ID."""
        if os.getenv("TOOBIT_LIVE_TRADING_ENABLED", "").lower() != "true":
            raise ToobitAPIError("B_balanced_3x live entry gate is closed")
        if symbol != "BTC-SWAP-USDT":
            raise ToobitAPIError("B_balanced_3x supports BTC-SWAP-USDT only")
        qty = Decimal(str(quantity))
        if not qty.is_finite() or qty <= 0:
            raise ValueError("entry quantity must be positive")
        contract = self.get_contract(symbol)
        if contract.get("quoteAsset") != "USDT" or contract.get("inverse") is True:
            raise ToobitAPIError("B_balanced_3x requires a linear USDT-margined contract")
        if contract.get("status") != "TRADING":
            raise ToobitAPIError("BTC-SWAP-USDT is not currently trading")
        minimum, step = contract_quantity_rules(contract)
        if qty < minimum or qty % step != 0:
            raise ToobitAPIError("B_balanced_3x entry quantity violates exchange contract rules")
        mark = self.get_mark_price(symbol)
        notional = qty * Decimal(str(contract["contractMultiplier"])) * mark
        self.configure_strategy_leverage(symbol, 3, notional)
        leverage = self.get_account_leverage(symbol)
        if int(leverage.get("leverage", 0)) != 3:
            raise ToobitAPIError("B_balanced_3x entry requires verified 3x leverage")
        positions = self.get_futures_positions(symbol=symbol)
        if any(abs(Decimal(str(row.get("position", "0")))) > 0 for row in positions):
            raise ToobitAPIError("BTC position already exists; refusing duplicate B_balanced_3x entry")
        if self.get_open_regular_orders(symbol):
            raise ToobitAPIError("BTC regular orders already exist; refusing duplicate entry")
        if self.get_open_algo_orders(symbol, stop_category="STOP") or self.get_open_algo_orders(
            symbol, stop_category="STOP_PROFIT_LOSS"
        ):
            raise ToobitAPIError("BTC conditional orders already exist; reconcile before entry")
        client_id = "b3x-entry-" + uuid.uuid4().hex[:20]
        body = {
            "symbol": symbol, "side": "BUY", "positionSide": "LONG",
            "type": "MARKET", "newClientOrderId": client_id,
            "quantity": format(qty, "f"), "category": "USDT",
        }
        request_error = None
        try:
            self._request("POST", "/api/v2/futures/order", body, signed=True)
        except Exception as exc:
            request_error = exc
        deadline = time.monotonic() + 5.0
        order = None
        last_error = None
        while time.monotonic() < deadline:
            try:
                order = self.get_regular_order(client_order_id=client_id)
                if order.get("symbol") != symbol or order.get("clientOrderId") != client_id:
                    raise ToobitAPIError("B_balanced_3x entry read-back identity mismatch")
                if order.get("side") != "BUY" or order.get("positionSide") != "LONG" or order.get("type") != "MARKET":
                    raise ToobitAPIError("B_balanced_3x entry read-back side/type mismatch")
                if order.get("status") in {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}:
                    break
            except Exception as exc:
                last_error = exc
            time.sleep(0.15)
        if order is None or order.get("status") not in {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}:
            # Market orders should normally fill immediately. If Toobit reports
            # NEW/PARTIALLY_FILLED or read-back timed out, cancel the remainder
            # by the idempotency key before considering a partial flatten.
            cancel_error = None
            try:
                self.cancel_regular_order(client_order_id=client_id)
            except Exception as exc:
                cancel_error = exc
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                try:
                    candidate = self.get_regular_order(client_order_id=client_id)
                    if candidate.get("clientOrderId") != client_id or candidate.get("symbol") != symbol:
                        raise ToobitAPIError("B_balanced_3x cancel reconciliation identity mismatch")
                    if candidate.get("status") in {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}:
                        order = candidate
                        break
                except Exception as exc:
                    last_error = exc
                time.sleep(0.15)
            if order is None or order.get("status") not in {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}:
                raise ToobitAPIError(
                    f"Ambiguous B_balanced_3x MARKET entry; do not retry; "
                    f"clientOrderId={client_id}; request_error={request_error}; "
                    f"cancel_error={cancel_error}; read_error={last_error}"
                )
        executed = Decimal(str(order.get("executedQty", "0")))
        average = Decimal(str(order.get("avgPrice", "0")))
        if not executed.is_finite() or executed < 0 or executed > qty:
            raise ToobitAPIError("Invalid B_balanced_3x entry executed quantity")
        if executed > 0 and (not average.is_finite() or average <= 0):
            raise ToobitAPIError("B_balanced_3x entry fill has no valid average price")
        if order.get("status") == "FILLED" and executed != qty:
            raise ToobitAPIError("B_balanced_3x FILLED entry quantity mismatch")
        return {
            "symbol": symbol, "clientOrderId": client_id, "status": order["status"],
            "requestedQuantity": qty, "executedQuantity": executed,
            "averageFillPrice": average, "requestError": str(request_error) if request_error else None,
            "rawOrder": order,
        }

    def close_b_balanced_market_position(
        self, symbol: str, *, require_catastrophe_stop: bool = True
    ) -> dict[str, Any]:
        """Close the one B_balanced_3x BTC long; preserve STOP_MARKET until flat."""
        if os.getenv("TOOBIT_LIVE_TRADING_ENABLED", "").lower() != "true":
            raise ToobitAPIError("B_balanced_3x live close gate is closed")
        if symbol != "BTC-SWAP-USDT":
            raise ToobitAPIError("B_balanced_3x supports BTC-SWAP-USDT only")
        all_positions = [
            row for row in self.get_futures_positions(symbol=symbol)
            if row.get("symbol") == symbol
            and abs(Decimal(str(row.get("position", "0")))) > 0
        ]
        if any(str(row.get("side", "")).upper() != "LONG" for row in all_positions):
            raise ToobitAPIError("A non-LONG BTC position exists; refusing B_balanced_3x close")
        matches = all_positions
        if not matches:
            # Flat is confirmed; only now may any orphaned strategy stop be canceled.
            orphaned = [
                row for row in self.get_open_algo_orders(symbol, stop_category="STOP")
                if row.get("symbol") == symbol and row.get("positionSide") == "LONG"
                and row.get("type") == "STOP_MARKET" and row.get("status") == "ORDER_NEW"
            ]
            canceled = []
            for stop in orphaned:
                if not stop.get("orderId"):
                    raise ToobitAPIError("Flat BTC account has an orphan stop without orderId")
                result = self._request(
                    "DELETE", "/api/v2/futures/algo-order",
                    {"orderId": stop["orderId"], "category": "USDT"}, signed=True,
                )
                if not isinstance(result, dict) or result.get("data", {}).get("status") != "ORDER_CANCELED":
                    raise ToobitAPIError("Orphan B_balanced_3x STOP_MARKET cancellation was not confirmed")
                canceled.append(str(stop["orderId"]))
            return {"closed": True, "already_flat": True, "canceled_stops": canceled}
        if len(matches) != 1:
            raise ToobitAPIError("Ambiguous BTC long position; refusing B_balanced_3x close")
        position = matches[0]
        qty = Decimal(str(position["position"]))
        available = Decimal(str(position["available"]))
        if qty <= 0 or not qty.is_finite() or available != qty:
            raise ToobitAPIError("BTC position has locked quantity; refusing B_balanced_3x close")
        active_stops = [
            row for row in self.get_open_algo_orders(symbol, stop_category="STOP")
            if row.get("symbol") == symbol and row.get("positionSide") == "LONG"
            and row.get("type") == "STOP_MARKET" and row.get("status") == "ORDER_NEW"
            and row.get("triggerBy") == "CONTRACT_PRICE"
            and Decimal(str(row.get("origQty", "0"))) >= qty
        ]
        if require_catastrophe_stop and len(active_stops) != 1:
            raise ToobitAPIError("Exactly one full-position B_balanced_3x catastrophe stop must remain during close")
        client_id = "b3x-close-" + uuid.uuid4().hex[:20]
        body = {
            "symbol": symbol, "side": "SELL", "positionSide": "LONG",
            "type": "MARKET", "newClientOrderId": client_id,
            "quantity": format(qty, "f"), "category": "USDT",
        }
        request_error = None
        try:
            self._request_v2_json("POST", "/api/v2/futures/order", body)
        except Exception as exc:
            request_error = exc
        deadline = time.monotonic() + 5.0
        order = None
        last_error = None
        while time.monotonic() < deadline:
            try:
                order = self.get_regular_order(client_order_id=client_id)
                if order.get("symbol") != symbol or order.get("clientOrderId") != client_id:
                    raise ToobitAPIError("B_balanced_3x close read-back identity mismatch")
                if order.get("side") != "SELL" or order.get("positionSide") != "LONG" or order.get("type") != "MARKET":
                    raise ToobitAPIError("B_balanced_3x close read-back side/type mismatch")
                if order.get("status") in {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}:
                    break
            except Exception as exc:
                last_error = exc
            time.sleep(0.15)
        if order is None or order.get("status") != "FILLED":
            raise ToobitAPIError(
                f"B_balanced_3x close not confirmed; catastrophe stop preserved; "
                f"clientOrderId={client_id}; request_error={request_error}; read_error={last_error}"
            )
        executed = Decimal(str(order.get("executedQty", "0")))
        if executed != qty:
            raise ToobitAPIError("B_balanced_3x close fill quantity mismatch; catastrophe stop preserved")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            remaining = [
                row for row in self.get_futures_positions(symbol=symbol, side="LONG")
                if row.get("symbol") == symbol and Decimal(str(row.get("position", "0"))) > 0
            ]
            if not remaining:
                break
            time.sleep(0.2)
        else:
            raise ToobitAPIError("B_balanced_3x close filled but exchange position is not flat; stop preserved")
        canceled = []
        for stop in active_stops:
            result = self._request(
                "DELETE", "/api/v2/futures/algo-order",
                {"orderId": stop["orderId"], "category": "USDT"}, signed=True,
            )
            if not isinstance(result, dict) or not isinstance(result.get("data"), dict):
                raise ToobitAPIError("Unexpected B_balanced_3x catastrophe stop cancellation response")
            if result["data"].get("status") != "ORDER_CANCELED":
                raise ToobitAPIError("B_balanced_3x catastrophe stop cancellation was not confirmed")
            canceled.append(str(stop["orderId"]))
        return {
            "closed": True, "symbol": symbol, "side": "LONG",
            "executedQuantity": executed, "averageFillPrice": Decimal(str(order.get("avgPrice", "0"))),
            "canceledStops": canceled, "requestError": str(request_error) if request_error else None,
        }

    def place_b_balanced_catastrophe_stop(
        self, symbol: str, side: str, quantity: Decimal | str | int | float,
        stop_price: Decimal | str | int | float,
    ) -> dict[str, Any]:
        """Place and verify the source-equivalent full-size CONTRACT_PRICE STOP_MARKET."""
        normalized = side.upper() if isinstance(side, str) else ""
        if normalized not in {"LONG", "SHORT"}:
            raise ValueError("side must be LONG or SHORT")
        qty, price = Decimal(str(quantity)), Decimal(str(stop_price))
        if not qty.is_finite() or qty <= 0 or not price.is_finite() or price <= 0:
            raise ValueError("stop quantity and price must be positive")
        positions = self.get_futures_positions(symbol=symbol, side=normalized)
        matches = [
            row for row in positions if row.get("symbol") == symbol
            and row.get("side") == normalized
            and Decimal(str(row.get("position", "0"))) > 0
        ]
        if len(matches) != 1 or Decimal(str(matches[0]["position"])) != qty:
            raise ToobitAPIError("Cannot place B_balanced_3x catastrophe stop: position quantity mismatch")
        book, _rtt = self.get_order_book_snapshot(symbol, limit=5)
        try:
            executable_reference = Decimal(str(book["b"][0][0])) if normalized == "LONG" else Decimal(str(book["a"][0][0]))
        except (KeyError, IndexError, TypeError, ValueError, ArithmeticError) as exc:
            raise ToobitAPIError("Cannot verify current contract price for catastrophe trigger") from exc
        if not executable_reference.is_finite() or executable_reference <= 0:
            raise ToobitAPIError("Invalid contract-price reference for catastrophe trigger")
        if (normalized == "LONG" and price >= executable_reference) or (
            normalized == "SHORT" and price <= executable_reference
        ):
            raise ToobitAPIError("Catastrophe stop is on the wrong side of current CONTRACT_PRICE")
        contract = self.get_contract(symbol)
        minimum, step = contract_quantity_rules(contract)
        if qty < minimum or qty % step != 0:
            raise ToobitAPIError("Catastrophe stop quantity violates current contract rules")
        price_filters = [
            row for row in contract.get("filters", [])
            if isinstance(row, dict) and row.get("filterType") == "PRICE_FILTER"
        ]
        if len(price_filters) != 1:
            raise ToobitAPIError("B_balanced_3x requires exactly one PRICE_FILTER for its catastrophe stop")
        tick = Decimal(str(price_filters[0].get("tickSize", "0")))
        if not tick.is_finite() or tick <= 0:
            raise ToobitAPIError("Invalid B_balanced_3x catastrophe stop tick size")
        rounding = ROUND_DOWN if normalized == "LONG" else ROUND_UP
        effective_price = (price / tick).to_integral_value(rounding=rounding) * tick
        if effective_price <= 0:
            raise ToobitAPIError("Rounded B_balanced_3x catastrophe stop price is invalid")
        client_id = "b3x-stop-" + uuid.uuid4().hex[:20]
        body = {
            "symbol": symbol,
            "side": "SELL" if normalized == "LONG" else "BUY",
            "positionSide": normalized,
            "type": "STOP_MARKET",
            "newClientOrderId": client_id,
            "quantity": format(qty, "f"),
            "stopPrice": format(effective_price, "f"),
            "triggerBy": "CONTRACT_PRICE",
            "category": "USDT",
        }
        request_error = None
        response = None
        try:
            response = self._request(
                "POST", "/api/v2/futures/algo-order", body, signed=True
            )
        except Exception as exc:
            request_error = exc
        deadline = time.monotonic() + 3.0
        verified = []
        last_error = None
        while time.monotonic() < deadline:
            try:
                rows = self.get_open_algo_orders(symbol, stop_category="STOP")
                verified = [
                    row for row in rows
                    if row.get("symbol") == symbol
                    and row.get("clientOrderId") == client_id
                    and row.get("type") == "STOP_MARKET"
                    and row.get("positionSide") == normalized
                    and row.get("side") == body["side"]
                    and row.get("status") == "ORDER_NEW"
                    and row.get("triggerBy") == "CONTRACT_PRICE"
                    and Decimal(str(row.get("stopPrice", "0"))) == effective_price
                    and Decimal(str(row.get("origQty", "0"))) == qty
                ]
                if len(verified) == 1:
                    break
            except Exception as exc:
                last_error = exc
            time.sleep(0.15)
        if len(verified) != 1:
            raise ToobitAPIError(
                "B_balanced_3x catastrophe STOP_MARKET was not verified; "
                f"request_error={request_error}; read_error={last_error}"
            )
        return {
            "verified": True, "order": verified[0],
            "effectiveStopPrice": effective_price,
            "request_error": str(request_error) if request_error else None,
        }

    def get_commission_rates(self, symbol: str) -> dict[str, Decimal]:
        """Read this account's actual Futures maker/taker fee rates for a symbol."""
        if not symbol or not symbol.strip():
            raise ValueError("symbol is required")
        data = self._request(
            "GET", "/api/v1/futures/commissionRate", {"symbol": symbol}, signed=True
        )
        required = ("openMakerFee", "openTakerFee", "closeMakerFee", "closeTakerFee")
        if not isinstance(data, dict) or any(key not in data for key in required):
            raise ToobitAPIError("Incomplete Futures commission-rate response")
        result: dict[str, Decimal] = {}
        for key in required:
            try:
                value = Decimal(str(data[key]))
            except Exception as exc:
                raise ToobitAPIError(f"Invalid commission rate field: {key}") from exc
            if not value.is_finite() or value < 0:
                raise ToobitAPIError(f"Invalid commission rate field: {key}")
            result[key] = value
        return result

    def get_user_trades(
        self, symbol: str, *, start_time_ms: int, end_time_ms: int, limit: int = 1000
    ) -> list[dict[str, Any]]:
        """Read fills (including realized PnL and commission) for UTC accounting."""
        if not symbol or not symbol.strip():
            raise ValueError("symbol is required")
        if start_time_ms < 0 or end_time_ms <= start_time_ms or not 1 <= limit <= 1000:
            raise ValueError("invalid trade-history time range or limit")
        data = self._request(
            "GET", "/api/v1/futures/userTrades",
            {"symbol": symbol, "startTime": start_time_ms, "endTime": end_time_ms, "limit": limit},
            signed=True,
        )
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise ToobitAPIError("Unexpected Futures user-trades response")
        required = {"id", "time", "symbol", "realizedPnl", "commission", "commissionAsset"}
        if any(not required.issubset(row) for row in data):
            raise ToobitAPIError("Malformed Futures user-trade row")
        return data

    def get_balance_flows(
        self, *, start_time_ms: int, end_time_ms: int, limit: int = 1000
    ) -> list[dict[str, Any]]:
        """Read Futures balance flows; callers must classify funding flow types explicitly."""
        if start_time_ms < 0 or end_time_ms <= start_time_ms or not 1 <= limit <= 1000:
            raise ValueError("invalid balance-flow time range or limit")
        data = self._request(
            "GET", "/api/v1/futures/balanceFlow",
            {"startTime": start_time_ms, "endTime": end_time_ms, "limit": limit},
            signed=True,
        )
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise ToobitAPIError("Unexpected Futures balance-flow response")
        return data

    def get_daily_risk_snapshot(self, *, timestamp_ms: int) -> dict[str, Decimal]:
        """Aggregate UTC-day realized PnL, fees, funding and current unrealized PnL.

        Uses Futures balance-flow categories PNL/FEE/FUNDING_SETTLEMENT and
        current open-position unrealized PnL. If the day exceeds one page or
        any required record is malformed, it refuses to return a partial total.
        """
        if int(timestamp_ms) <= 0:
            raise ValueError("timestamp_ms must be positive")
        now = datetime.fromtimestamp(int(timestamp_ms) / 1000, tz=timezone.utc)
        start = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
        start_ms = int(start.timestamp() * 1000)
        end_ms = start_ms + 86_400_000
        flows = self.get_balance_flows(
            start_time_ms=max(0, start_ms - 1), end_time_ms=min(end_ms, int(timestamp_ms) + 1),
            limit=1000,
        )
        if len(flows) >= 1000:
            raise ToobitAPIError("UTC daily balance-flow history reached page limit; refusing partial risk accounting")

        realized = Decimal("0")
        fees = Decimal("0")
        funding_paid = Decimal("0")
        for row in flows:
            try:
                created = int(row["created"])
                coin = row.get("coinId", row.get("coin"))
                flow_type = str(row["flowType"])
                change = Decimal(str(row["change"]))
            except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
                raise ToobitAPIError("Malformed Futures balance-flow row; daily risk accounting unavailable") from exc
            if not change.is_finite() or created < start_ms or created > int(timestamp_ms):
                raise ToobitAPIError("Invalid or out-of-window Futures balance-flow row")
            if coin != "USDT":
                continue
            if flow_type == "PNL":
                realized += change
            elif flow_type == "FEE":
                fees -= change
            elif flow_type == "FUNDING_SETTLEMENT":
                funding_paid -= change

        positions = self.get_futures_positions()
        unrealized = Decimal("0")
        for row in positions:
            try:
                quantity = Decimal(str(row["position"]))
                value = Decimal(str(row["unrealizedPnL"]))
            except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
                raise ToobitAPIError("Malformed open-position PnL; daily risk accounting unavailable") from exc
            if not quantity.is_finite() or not value.is_finite() or quantity < 0:
                raise ToobitAPIError("Invalid open-position PnL; daily risk accounting unavailable")
            if quantity > 0:
                unrealized += value

        return {
            "realized_pnl_usdt": realized,
            "unrealized_pnl_usdt": unrealized,
            "fees_usdt": fees,
            "funding_paid_usdt": funding_paid,
        }

    def close_position_with_ioc_and_preserve_stop(
        self, symbol: str, side: str, *, allow_live_close: bool = False,
        max_attempts: int = 3, timeout_seconds: float = 12.0,
        require_stop: bool = True, max_slippage: Decimal | str = "0.003",
        require_isolated: bool = True,
        algo_stop_category: str = "STOP_PROFIT_LOSS",
    ) -> dict[str, Any]:
        """Close an isolated position using a reconciled CLOSE-side IOC order.

        By default, retain and verify the existing Mark Price stop until flat.
        Strategies without exchange-side stops may explicitly set require_stop=False;
        no stop is created, replaced, or moved by this close path.
        """
        if os.getenv("TOOBIT_LIVE_TRADING_ENABLED", "").lower() != "true" or allow_live_close is not True:
            raise ToobitAPIError("Live close gate is closed")
        normalized_side = side.upper() if isinstance(side, str) else ""
        if not symbol or normalized_side not in {"LONG", "SHORT"}:
            raise ValueError("valid symbol and LONG/SHORT side are required")
        if not 1 <= max_attempts <= 5 or not 1 <= timeout_seconds <= 60:
            raise ValueError("invalid close retry/timeout bounds")
        if algo_stop_category not in {"STOP", "STOP_PROFIT_LOSS"}:
            raise ValueError("unsupported algo stop category")

        deadline = time.monotonic() + timeout_seconds
        attempts: list[dict[str, Any]] = []
        for attempt in range(max_attempts):
            rows = self.get_futures_positions(symbol=symbol, side=normalized_side)
            matches = [
                row for row in rows if row.get("symbol") == symbol
                and row.get("side") == normalized_side
                and Decimal(str(row.get("position", "0"))) > 0
            ]
            if not matches:
                # Flat is confirmed: only now may the stale protective stop be removed.
                algo = self.get_open_algo_orders(symbol, stop_category=algo_stop_category)
                if algo_stop_category == "STOP":
                    stops = [
                        row for row in algo if row.get("symbol") == symbol
                        and row.get("positionSide") == normalized_side
                        and row.get("type") == "STOP_MARKET"
                        and row.get("status") == "ORDER_NEW"
                    ]
                else:
                    stops = [
                        row for row in algo if row.get("symbol") == symbol
                        and row.get("positionSide") == normalized_side
                        and row.get("stopOrderType") == "STOP_LOSS"
                        and row.get("stopType", "FIXED_STOP") == "FIXED_STOP"
                        and row.get("status") == "ORDER_NEW"
                    ]
                canceled = []
                for stop in stops:
                    if not stop.get("orderId"):
                        raise ToobitAPIError("Flat position has a stop without orderId; manual cleanup required")
                    result = self._request(
                        "DELETE", "/api/v2/futures/algo-order",
                        {"orderId": stop["orderId"], "category": "USDT"}, signed=True,
                    )
                    if not isinstance(result, dict) or not isinstance(result.get("data"), dict):
                        raise ToobitAPIError("Unexpected algo-stop cancellation response after flat confirmation")
                    if result["data"].get("status") != "ORDER_CANCELED":
                        raise ToobitAPIError("Protective stop cancellation was not confirmed")
                    canceled.append(str(stop["orderId"]))
                return {"closed": True, "symbol": symbol, "side": normalized_side,
                        "attempts": attempts, "canceledStops": canceled}

            if len(matches) != 1:
                raise ToobitAPIError("Ambiguous position rows; refusing emergency close")
            position = matches[0]
            if require_isolated and position.get("marginType") != "ISOLATED":
                raise ToobitAPIError("Emergency IOC close refused: position is not ISOLATED")
            quantity = Decimal(str(position["position"]))
            available = Decimal(str(position["available"]))
            if not quantity.is_finite() or quantity <= 0 or not available.is_finite():
                raise ToobitAPIError("Invalid live close quantity")
            if available != quantity:
                raise ToobitAPIError(
                    "Position has locked contracts or external pending orders; refusing close to avoid over-closing"
                )

            if require_stop:
                active_rows = self.get_open_algo_orders(symbol, stop_category=algo_stop_category)
                if algo_stop_category == "STOP":
                    active = [
                        row for row in active_rows if row.get("symbol") == symbol
                        and row.get("positionSide") == normalized_side
                        and row.get("type") == "STOP_MARKET"
                        and row.get("status") == "ORDER_NEW"
                        and row.get("triggerBy") == "CONTRACT_PRICE"
                    ]
                else:
                    active = [
                        row for row in active_rows if row.get("symbol") == symbol
                        and row.get("positionSide") == normalized_side
                        and row.get("stopOrderType") == "STOP_LOSS"
                        and row.get("stopType", "FIXED_STOP") == "FIXED_STOP"
                        and row.get("status") == "ORDER_NEW"
                        and row.get("triggerBy") == "MARK_PRICE"
                    ]
                if len(active) != 1:
                    raise ToobitAPIError(
                        "Exactly one active Mark Price stop must remain before IOC close"
                    )
                try:
                    stop_quantity = Decimal(str(active[0].get("origQty", "0")))
                    stop_price = Decimal(str(active[0]["stopPrice"]))
                except Exception as exc:
                    raise ToobitAPIError("Cannot validate protective stop before IOC close") from exc
                if not stop_price.is_finite() or stop_price <= 0:
                    raise ToobitAPIError("Protective Mark Price stop price is invalid")
                if stop_quantity != 0 and stop_quantity < quantity:
                    raise ToobitAPIError("Protective Mark Price stop does not cover the full position")
            contract = self.get_contract(symbol)
            minimum, step = contract_quantity_rules(contract)
            if quantity < minimum or quantity % step != 0:
                raise ToobitAPIError("Live position quantity violates current LOT_SIZE; cannot safely close")
            book, rtt = self.get_order_book_snapshot(symbol, limit=100)
            if rtt > 2000:
                raise ToobitAPIError("Emergency close order-book request exceeded 2 seconds")
            close_plan = build_ioc_limit_plan(
                side=("SHORT" if normalized_side == "LONG" else "LONG"),
                contracts=quantity,
                contract_multiplier=contract["contractMultiplier"],
                bids=book["b"], asks=book["a"],
                price_tick=next(x["tickSize"] for x in contract["filters"] if x.get("filterType") == "PRICE_FILTER"),
                max_slippage=max_slippage, min_depth_multiple="1",
            )
            client_id = f"bot-close-{int(time.time() * 1000)}-{attempt}"
            close_side = "SELL_CLOSE" if normalized_side == "LONG" else "BUY_CLOSE"
            request_error = None
            response = None
            try:
                response = self._request(
                    "POST", "/api/v1/futures/order",
                    {
                        "symbol": symbol, "side": close_side, "type": "LIMIT",
                        "price": format(close_plan.limit_price, "f"),
                        "priceType": "INPUT", "quantity": format(quantity, "f"),
                        "timeInForce": "IOC", "newClientOrderId": client_id,
                        "category": "USDT",
                    }, signed=True,
                )
                if not isinstance(response, dict) or not response.get("orderId"):
                    raise ToobitAPIError("IOC close response did not include orderId")
            except Exception as exc:
                request_error = exc
                # Resolve an ambiguous request by its client ID; never blindly resubmit.
                try:
                    queried = self._request(
                        "GET", "/api/v1/futures/order",
                        {"origClientOrderId": client_id, "category": "USDT"}, signed=True,
                    )
                    if not isinstance(queried, dict) or queried.get("clientOrderId") != client_id:
                        raise ToobitAPIError("Could not reconcile ambiguous IOC close by clientOrderId")
                    response = queried
                except Exception as query_error:
                    raise ToobitAPIError(
                        f"Ambiguous close submission; do not retry. Protective stop remains active. "
                        f"submit_error={request_error}; lookup_error={query_error}"
                    ) from query_error

            attempts.append({
                "clientOrderId": client_id,
                "orderId": str(response.get("orderId", "")),
                "requestedQuantity": quantity,
                "limitPrice": close_plan.limit_price,
                "requestError": str(request_error) if request_error else None,
                "status": response.get("status"),
            })
            # IOC is terminal at exchange matching; reconcile remaining live position.
            time.sleep(0.25)
            if time.monotonic() >= deadline:
                break

        remaining_rows = self.get_futures_positions(symbol=symbol, side=normalized_side)
        remaining = sum((
            Decimal(str(row.get("position", "0"))) for row in remaining_rows
            if row.get("symbol") == symbol and row.get("side") == normalized_side
        ), Decimal("0"))
        if remaining > 0:
            raise ToobitAPIError(
                f"IOC close incomplete; {remaining} contracts remain. "
                + ("Protective Mark Price stop remains active." if require_stop else "No protective stop is configured by this strategy.")
            )
        # Flat is confirmed; only now remove the obsolete fixed stop.
        algo = self.get_open_algo_orders(symbol, stop_category=algo_stop_category)
        if algo_stop_category == "STOP":
            stops = [
                row for row in algo if row.get("symbol") == symbol
                and row.get("positionSide") == normalized_side
                and row.get("type") == "STOP_MARKET"
                and row.get("status") == "ORDER_NEW"
            ]
        else:
            stops = [
                row for row in algo if row.get("symbol") == symbol
                and row.get("positionSide") == normalized_side
                and row.get("stopOrderType") == "STOP_LOSS"
                and row.get("stopType", "FIXED_STOP") == "FIXED_STOP"
                and row.get("status") == "ORDER_NEW"
            ]
        canceled = []
        for stop in stops:
            if not stop.get("orderId"):
                raise ToobitAPIError("Flat position has a stop without orderId; manual cleanup required")
            result = self._request(
                "DELETE", "/api/v2/futures/algo-order",
                {"orderId": stop["orderId"], "category": "USDT"}, signed=True,
            )
            if not isinstance(result, dict) or not isinstance(result.get("data"), dict):
                raise ToobitAPIError("Unexpected algo-stop cancellation response after flat confirmation")
            if result["data"].get("status") != "ORDER_CANCELED":
                raise ToobitAPIError("Protective stop cancellation was not confirmed")
            canceled.append(str(stop["orderId"]))
        return {"closed": True, "symbol": symbol, "side": normalized_side,
                "attempts": attempts, "canceledStops": canceled}

    def flash_close_position(
        self, symbol: str, side: str, *, timeout_seconds: float = 5.0
    ) -> dict[str, Any]:
        """Emergency-close exactly one isolated position and verify it is gone.

        This is a live account mutation. It must only be called by a separately
        approved emergency-recovery workflow, never by the read-only scanner.
        """
        if not symbol or not symbol.strip():
            raise ValueError("symbol is required")
        normalized_side = side.upper() if isinstance(side, str) else ""
        if normalized_side not in {"LONG", "SHORT"}:
            raise ValueError("side must be LONG or SHORT")
        if timeout_seconds <= 0 or timeout_seconds > 30:
            raise ValueError("timeout_seconds must be in (0, 30]")

        positions = self.get_futures_positions(symbol=symbol, side=normalized_side)
        open_rows = [
            row for row in positions
            if row.get("symbol") == symbol and row.get("side") == normalized_side
            and Decimal(str(row.get("position", "0"))) > 0
        ]
        if len(open_rows) != 1:
            raise ToobitAPIError(
                f"Emergency close requires exactly one open {normalized_side} position for {symbol}"
            )
        if open_rows[0].get("marginType") != "ISOLATED":
            raise ToobitAPIError("Emergency close refused: position is not ISOLATED")

        response: dict[str, Any] | None = None
        request_error: Exception | None = None
        try:
            response = self._request(
                "POST", "/api/v1/futures/flashClose",
                {"symbol": symbol, "side": normalized_side}, signed=True,
            )
            if not isinstance(response, dict) or not response.get("orderId"):
                raise ToobitAPIError("Flash-close response did not contain an orderId")
        except Exception as exc:
            # A network timeout can happen after the exchange accepted the close.
            # Always reconcile position state before deciding whether it failed.
            request_error = exc

        deadline = time.monotonic() + timeout_seconds
        last_quantity = Decimal("0")
        while time.monotonic() < deadline:
            current = self.get_futures_positions(symbol=symbol, side=normalized_side)
            remaining = [
                row for row in current
                if row.get("symbol") == symbol and row.get("side") == normalized_side
                and Decimal(str(row.get("position", "0"))) > 0
            ]
            last_quantity = sum((Decimal(str(row["position"])) for row in remaining), Decimal("0"))
            if not remaining:
                return {
                    "closed": True,
                    "symbol": symbol,
                    "side": normalized_side,
                    "orderId": response.get("orderId") if response else None,
                    "request_error": str(request_error) if request_error else None,
                }
            time.sleep(0.25)
        raise ToobitAPIError(
            f"Emergency close could not be verified; remaining contracts={last_quantity}; "
            f"request_error={request_error}"
        )


    def _request_v2_json(
        self, method: str, path: str, body: dict[str, Any], *,
        extra_query: dict[str, Any] | None = None, signed: bool = True,
    ) -> Any:
        """Send compact JSON to a v2 route, signing query + exact raw body."""
        if not path.startswith("/api/v2/"):
            raise ValueError("JSON signing helper is restricted to /api/v2/ routes")
        if not isinstance(body, dict) or not body:
            raise ValueError("v2 JSON body must be a non-empty object")
        payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
        query: dict[str, Any] = dict(extra_query or {})
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if signed:
            if not self.api_key or not self.api_secret:
                raise ToobitAPIError("API credentials are required for signed v2 requests")
            query["timestamp"] = int(time.time() * 1000)
            query["recvWindow"] = 5000
            headers["X-BB-APIKEY"] = self.api_key
        query_string = urlencode(query)
        if signed:
            signature_input = query_string + payload
            signature = hmac.new(
                self.api_secret.encode("utf-8"),
                signature_input.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            url_query = query_string + "&signature=" + signature
        else:
            url_query = query_string
        url = f"{self.BASE_URL}{path}" + (f"?{url_query}" if url_query else "")
        request = Request(url, data=payload.encode("utf-8"), headers=headers, method=method)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8")
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise ToobitAPIError(f"Toobit HTTP {exc.code}: {detail}") from exc
        except (URLError, TimeoutError) as exc:
            raise ToobitAPIError(f"Toobit v2 network outcome may be unknown: {exc}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ToobitAPIError("Toobit v2 returned invalid JSON; outcome may be unknown") from exc
        if not isinstance(data, dict) or data.get("code") != 200:
            raise ToobitAPIError(
                f"Toobit v2 API error {data.get('code') if isinstance(data, dict) else 'unknown'}: "
                f"{data.get('msg') if isinstance(data, dict) else 'unexpected response'}"
            )
        return data.get("data")

    def get_regular_order(
        self, *, order_id: str | None = None, client_order_id: str | None = None
    ) -> dict[str, Any]:
        if bool(order_id) == bool(client_order_id):
            raise ValueError("provide exactly one of order_id or client_order_id")
        params = {"orderId": order_id} if order_id else {"origClientOrderId": client_order_id}
        params["category"] = "USDT"
        response = self._request("GET", "/api/v2/futures/order", params, signed=True)
        if not isinstance(response, dict) or not isinstance(response.get("data"), dict):
            raise ToobitAPIError("Unexpected v2 regular-order lookup response")
        return response["data"]

    def get_open_regular_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": 1000, "category": "USDT"}
        if symbol:
            params["symbol"] = symbol
        response = self._request("GET", "/api/v2/futures/open-orders", params, signed=True)
        if not isinstance(response, dict) or not isinstance(response.get("data"), list):
            raise ToobitAPIError("Unexpected v2 open-orders response")
        if any(not isinstance(row, dict) for row in response["data"]):
            raise ToobitAPIError("Malformed v2 open-order row")
        return response["data"]

    def cancel_regular_order(self, *, order_id: str | None = None, client_order_id: str | None = None) -> dict[str, Any]:
        if bool(order_id) == bool(client_order_id):
            raise ValueError("provide exactly one of order_id or client_order_id")
        params = {"orderId": order_id} if order_id else {"origClientOrderId": client_order_id}
        params["category"] = "USDT"
        response = self._request("DELETE", "/api/v2/futures/order", params, signed=True)
        if not isinstance(response, dict) or not isinstance(response.get("data"), dict):
            raise ToobitAPIError("Unexpected v2 cancel-order response")
        return response["data"]

    def get_order_book_snapshot(
        self, symbol: str, *, limit: int = 100
    ) -> tuple[dict[str, Any], float]:
        """Fetch one live depth snapshot and return its measured REST round-trip ms."""
        if not symbol or not symbol.strip():
            raise ValueError("symbol is required")
        if limit not in {5, 10, 20, 50, 100, 500, 1000}:
            raise ValueError("unsupported order-book depth limit")
        started = time.monotonic()
        data = self._request(
            "GET", "/quote/v1/depth", {"symbol": symbol, "limit": limit}
        )
        rtt_ms = (time.monotonic() - started) * 1000
        if (
            not isinstance(data, dict) or not {"t", "b", "a"}.issubset(data)
            or not isinstance(data["b"], list) or not isinstance(data["a"], list)
        ):
            raise ToobitAPIError("Malformed live execution order-book response")
        try:
            matching_time = int(data["t"])
        except (TypeError, ValueError) as exc:
            raise ToobitAPIError("Order-book matching timestamp is invalid") from exc
        if matching_time <= 0 or not data["b"] or not data["a"]:
            raise ToobitAPIError("Order book has no valid timestamp or executable side")
        return data, rtt_ms

    def place_ioc_limit_order(
        self, *, symbol: str, side: str,
        quantity_contracts: Decimal | str | int | float,
        planned_total_risk_usdt: Decimal | str | int | float | None,
        allow_live_order: bool = False, reconcile_timeout_seconds: float = 3.0,
        max_slippage: Decimal | str = "0.003",
        enforce_daily_loss_limit: bool = True,
        require_isolated_margin: bool = True,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        """Submit one explicitly enabled IOC opening order and reconcile its final fill.

        This is a live TRADE mutation. For legacy callers, a positive planned
        risk value is capped at 6 USDT. Strategy callers may pass None because
        this strategy exits on its daily signal rather than fixed TP/SL orders.
        """
        if os.getenv("TOOBIT_LIVE_TRADING_ENABLED", "").lower() != "true" or allow_live_order is not True:
            raise ToobitAPIError("Live order gate is closed; explicit code and environment opt-in are both required")
        if not symbol or not symbol.strip():
            raise ValueError("symbol is required")
        normalized_side = side.upper() if isinstance(side, str) else ""
        if normalized_side not in {"LONG", "SHORT"}:
            raise ValueError("side must be LONG or SHORT")
        quantity = Decimal(str(quantity_contracts))
        risk = None if planned_total_risk_usdt is None else Decimal(str(planned_total_risk_usdt))
        slip_cap = Decimal(str(max_slippage))
        if not quantity.is_finite() or quantity <= 0:
            raise ValueError("quantity_contracts must be finite and positive")
        if risk is not None and (not risk.is_finite() or risk <= 0 or risk > Decimal("6.00")):
            raise ToobitAPIError("Planned all-in trade risk must be positive and <= 6.00 USDT")
        if not slip_cap.is_finite() or slip_cap <= 0 or slip_cap >= 1:
            raise ValueError("max_slippage must be positive and below 100%")

        # Legacy callers retain the historical daily loss gate by default.
        # Dedicated strategy callers opt out when their own specification has
        # no account-wide daily-loss rule.
        if enforce_daily_loss_limit:
            risk_timestamp_ms = int(time.time() * 1000)
            daily_snapshot = self.get_daily_risk_snapshot(timestamp_ms=risk_timestamp_ms)
            daily_state = update_daily_snapshot(
                new_daily_state(utc_day_key(risk_timestamp_ms)), **daily_snapshot
            )
            if daily_loss_limit_hit(daily_state, limit_usdt=DEFAULT_DAILY_LOSS_LIMIT):
                raise ToobitAPIError(
                    f"Daily loss limit reached ({DEFAULT_DAILY_LOSS_LIMIT} USDT); "
                    "new entries are blocked until next UTC day"
                )

        contract = self.get_contract(symbol)
        if contract.get("quoteAsset") != "USDT" or contract.get("inverse") is True:
            raise ToobitAPIError("Only linear USDT-margined contracts are allowed")
        if not any(row.get("filterType") == "PRICE_FILTER" for row in contract.get("filters", [])):
            raise ToobitAPIError("Contract has no PRICE_FILTER; refusing IOC order")
        price_filter = next(row for row in contract["filters"] if row.get("filterType") == "PRICE_FILTER")
        tick = Decimal(str(price_filter.get("tickSize", "0")))
        minimum_price = Decimal(str(price_filter.get("minPrice", "0")))
        maximum_price = Decimal(str(price_filter.get("maxPrice", "0")))
        if tick <= 0 or minimum_price <= 0 or maximum_price < minimum_price:
            raise ToobitAPIError("Invalid current exchange PRICE_FILTER")
        try:
            minimum_contracts, quantity_step = contract_quantity_rules(contract)
        except ValueError as exc:
            raise ToobitAPIError(f"Cannot validate IOC contract quantity: {exc}") from exc
        if quantity < minimum_contracts or quantity % quantity_step != 0:
            raise ToobitAPIError("IOC quantity violates current LOT_SIZE/minTradePrecision rules")
        if quantity * Decimal(str(contract["contractMultiplier"])) <= 0:
            raise ToobitAPIError("Invalid contract multiplier for IOC sizing")

        # Re-fetch depth inside the execution method; never trust a caller-supplied
        # book snapshot or price plan. REST round-trip must remain <= 2 seconds.
        book, book_rtt_ms = self.get_order_book_snapshot(symbol, limit=100)
        if book_rtt_ms > 2000:
            raise ToobitAPIError("Execution order-book request exceeded 2 seconds")
        try:
            plan = build_ioc_limit_plan(
                side=normalized_side,
                contracts=quantity,
                contract_multiplier=contract["contractMultiplier"],
                bids=book["b"], asks=book["a"], price_tick=tick,
                max_slippage=slip_cap, min_depth_multiple="3",
            )
        except (KeyError, ValueError, ArithmeticError) as exc:
            raise ToobitAPIError(f"Live IOC order-book preflight failed: {exc}") from exc
        if plan.limit_price < minimum_price or plan.limit_price > maximum_price:
            raise ToobitAPIError("IOC price is outside current exchange PRICE_FILTER bounds")

        # Margin-mode requirements belong to the calling strategy. Supertrend
        # requires isolated 1x; Donchian's tested sizing rule is 1x gross exposure
        # and deliberately preserves the account's existing margin mode.
        account = self.get_account_leverage(symbol)
        if require_isolated_margin and account.get("marginType") != "ISOLATED":
            raise ToobitAPIError("IOC entry refused: this strategy requires ISOLATED margin")

        # Enforce the shared account-wide position cap again immediately before
        # submission. A position on this same symbol always blocks duplicate exposure.
        positions = self.get_futures_positions()
        open_positions = [
            row for row in positions
            if abs(Decimal(str(row.get("position", "0")))) > 0
        ]
        same_symbol_positions = [row for row in open_positions if row.get("symbol") == symbol]
        if any(row.get("side") != normalized_side for row in same_symbol_positions):
            raise ToobitAPIError(
                f"An opposite-side position already exists for {symbol}; refusing to hedge the strategy position"
            )

        # Pending regular orders and STOP plan orders could independently
        # create additional exposure, so keep the account-wide gate for them.
        existing_orders = self.get_open_regular_orders()
        if len(existing_orders) >= 1000:
            raise ToobitAPIError("Open-order response reached API page limit; account state is ambiguous")
        if existing_orders:
            raise ToobitAPIError("Existing account regular orders found; refusing a new entry")
        if self.get_open_algo_orders(stop_category="STOP"):
            raise ToobitAPIError("Existing account conditional entry orders found; refusing a new entry")

        # Existing TP/SL orders protecting current positions are expected.
        protected_keys = {(row.get("symbol"), row.get("side")) for row in open_positions}
        orphan_protection = [
            order for order in self.get_open_algo_orders(stop_category="STOP_PROFIT_LOSS")
            if (order.get("symbol"), order.get("positionSide")) not in protected_keys
        ]
        if orphan_protection:
            raise ToobitAPIError(
                "Unmatched account TP/SL orders exist; refusing a new entry until reconciled"
            )
        client_id = client_order_id or ("bot-ioc-" + uuid.uuid4().hex[:24])
        if (not isinstance(client_id, str) or not client_id
                or len(client_id) > 36
                or any(not (ch.isalnum() or ch == "-") for ch in client_id)):
            raise ValueError("client_order_id must be 1-36 alphanumeric/hyphen characters")
        body = {
            "symbol": symbol,
            "side": plan.exchange_side,
            "positionSide": plan.position_side,
            "type": "LIMIT",
            "newClientOrderId": client_id,
            "quantity": format(quantity, "f"),
            "price": format(plan.limit_price, "f"),
            "timeInForce": "IOC",
            "category": "USDT",
        }
        submission_error: Exception | None = None
        try:
            # The single-order route accepts signed parameters in the query
            # string. Keep JSON-body signing for routes that explicitly require
            # a JSON payload (for example batch-orders).
            self._request("POST", "/api/v2/futures/order", body, signed=True)
        except Exception as exc:
            # Never blindly retry an ambiguous order submission.
            submission_error = exc

        deadline = time.monotonic() + min(max(reconcile_timeout_seconds, 0.5), 10.0)
        order: dict[str, Any] | None = None
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                order = self.get_regular_order(client_order_id=client_id)
                if order.get("symbol") != symbol or order.get("clientOrderId") != client_id:
                    raise ToobitAPIError("Order read-back identity mismatch")
                if order.get("side") != plan.exchange_side or order.get("positionSide") != plan.position_side:
                    raise ToobitAPIError("Order read-back side mismatch")
                if order.get("timeInForce") != "IOC" or order.get("type") != "LIMIT":
                    raise ToobitAPIError("Exchange read-back does not confirm LIMIT IOC")
                status = order.get("status")
                if status in {"FILLED", "CANCELED", "REJECTED"}:
                    break
                last_error = ToobitAPIError(f"IOC order remains non-terminal: {status}")
            except Exception as exc:
                order = None
                last_error = exc
            time.sleep(0.15)

        if order is None:
            raise ToobitAPIError(
                f"IOC submission outcome is unknown; do not retry. clientOrderId={client_id}; "
                f"submit_error={submission_error}; lookup_error={last_error}"
            )
        if order.get("status") not in {"FILLED", "CANCELED", "REJECTED"}:
            try:
                self.cancel_regular_order(client_order_id=client_id)
                order = self.get_regular_order(client_order_id=client_id)
            except Exception as exc:
                raise ToobitAPIError(
                    f"IOC remainder could not be canceled/reconciled; manual account check required; "
                    f"clientOrderId={client_id}; error={exc}"
                ) from exc
        if order.get("status") not in {"FILLED", "CANCELED", "REJECTED"}:
            raise ToobitAPIError(
                f"IOC order is not terminal after cancel/reconciliation: {order.get('status')}; "
                f"clientOrderId={client_id}"
            )

        try:
            original = Decimal(str(order["origQty"]))
            executed = Decimal(str(order["executedQty"]))
            average = Decimal(str(order["avgPrice"]))
            limit_price = Decimal(str(order["price"]))
        except (KeyError, ArithmeticError, ValueError) as exc:
            raise ToobitAPIError("Malformed IOC final order quantities/prices") from exc
        if any(not value.is_finite() for value in (original, executed, average, limit_price)):
            raise ToobitAPIError("Non-finite IOC final order fields")
        if original != quantity or executed < 0 or executed > original:
            raise ToobitAPIError("IOC final quantity does not reconcile with submitted order")
        if executed > 0 and average <= 0:
            raise ToobitAPIError("Non-zero IOC fill has no valid average fill price")
        if executed > 0 and plan.side == "LONG" and average > plan.limit_price:
            raise ToobitAPIError("Average LONG fill price exceeded the IOC limit price")
        if executed > 0 and plan.side == "SHORT" and average < plan.limit_price:
            raise ToobitAPIError("Average SHORT fill price breached the IOC limit price")
        if executed == 0 and average != 0:
            raise ToobitAPIError("Zero-fill IOC has an unexpected average fill price")
        if limit_price != plan.limit_price:
            raise ToobitAPIError("Exchange IOC limit price differs from requested price cap")
        if order.get("status") == "FILLED" and executed != original:
            raise ToobitAPIError("FILLED IOC status does not match executed quantity")
        return {
            "symbol": symbol, "clientOrderId": client_id,
            "status": order["status"], "originalQuantity": original,
            "executedQuantity": executed, "averageFillPrice": average,
            "limitPrice": limit_price, "partialFill": executed > 0 and executed < original,
            "submissionError": str(submission_error) if submission_error else None,
            "rawOrder": order,
        }

    def place_ioc_entry_and_protect(
        self, *, symbol: str, side: str,
        quantity_contracts: Decimal | str | int | float,
        planned_total_risk_usdt: Decimal | str | int | float,
        allow_live_order: bool = False,
    ) -> dict[str, Any]:
        """IOC entry followed by verified full-position -32% SL / +100% TP.

        Both exits use Toobit's Mark Price trigger. If either cannot be verified,
        the position is emergency-closed and the close is reconciled.
        """
        if os.getenv("TOOBIT_LIVE_TRADING_ENABLED", "").lower() != "true" or allow_live_order is not True:
            raise ToobitAPIError("Live entry/take-profit gate is closed")
        normalized_side = side.upper() if isinstance(side, str) else ""
        if normalized_side not in {"LONG", "SHORT"}:
            raise ValueError("side must be LONG or SHORT")

        entry_result: dict[str, Any] | None = None
        entry_error: Exception | None = None
        try:
            entry_result = self.place_ioc_limit_order(
                symbol=symbol, side=normalized_side,
                quantity_contracts=quantity_contracts,
                planned_total_risk_usdt=planned_total_risk_usdt,
                allow_live_order=True,
            )
            if entry_result["executedQuantity"] == 0:
                return {"opened": False, "protected": False, "entry": entry_result}
        except Exception as exc:
            entry_error = exc

        deadline = time.monotonic() + 5.0
        open_positions: list[dict[str, Any]] = []
        last_position_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                positions = self.get_futures_positions(symbol=symbol, side=normalized_side)
                open_positions = [
                    row for row in positions
                    if row.get("symbol") == symbol
                    and row.get("side") == normalized_side
                    and Decimal(str(row.get("position", "0"))) > 0
                ]
                last_position_error = None
                if open_positions:
                    break
            except Exception as exc:
                last_position_error = exc
            time.sleep(0.2)
        if not open_positions:
            raise ToobitAPIError(
                f"CRITICAL: IOC fill may exist but no exchange position became visible within 5 seconds; "
                f"do not retry; manually reconcile. entry_error={entry_error}; position_error={last_position_error}"
            )
        if len(open_positions) != 1:
            raise ToobitAPIError("CRITICAL: ambiguous exchange position count; manual reconciliation required")

        position = open_positions[0]
        if position.get("marginType") != "ISOLATED":
            raise ToobitAPIError("CRITICAL: position is not ISOLATED; automatic TP/close recovery refused")
        try:
            actual_quantity = Decimal(str(position["position"]))
            actual_entry = Decimal(str(position["avgPrice"]))
            position_value = Decimal(str(position["positionValue"]))
            allocated_margin = Decimal(str(position["margin"]))
            metrics = (actual_quantity, actual_entry, position_value, allocated_margin)
            if any(not value.is_finite() or value <= 0 for value in metrics):
                raise ValueError("invalid live quantity, entry, position value or isolated margin")
            leverage = position_value / allocated_margin
            if not leverage.is_finite() or leverage < 1:
                raise ValueError("invalid effective leverage derived from position value / margin")
            contract = self.get_contract(symbol)
            price_filters = [row for row in contract.get("filters", []) if row.get("filterType") == "PRICE_FILTER"]
            if len(price_filters) != 1:
                raise ValueError("missing or ambiguous PRICE_FILTER")
            tick = Decimal(str(price_filters[0]["tickSize"]))
            if not tick.is_finite() or tick <= 0:
                raise ValueError("invalid price tick")
            raw_stop = stop_price_from_entry(actual_entry, leverage, normalized_side, "-32")
            raw_target = stop_price_from_entry(actual_entry, leverage, normalized_side, "100")
            stop_rounding = ROUND_FLOOR if normalized_side == "LONG" else ROUND_CEILING
            target_rounding = ROUND_CEILING if normalized_side == "LONG" else ROUND_FLOOR
            stop_price = (raw_stop / tick).to_integral_value(rounding=stop_rounding) * tick
            target_price = (raw_target / tick).to_integral_value(rounding=target_rounding) * tick
            if stop_price <= 0 or target_price <= 0:
                raise ValueError("rounded stop-loss or take-profit price is not positive")
        except (KeyError, StopIteration, ValueError, ArithmeticError) as exc:
            try:
                close_result = self.flash_close_position(symbol, normalized_side)
                self.cancel_position_exit_orders(symbol, normalized_side)
            except Exception as close_error:
                raise ToobitAPIError(
                    f"CRITICAL: TP/SL prices could not be calculated and emergency close/cleanup failed; "
                    f"manual intervention required. tp_error={exc}; close_error={close_error}"
                ) from close_error
            return {"opened": True, "protected": False, "emergencyClosed": True,
                    "close": close_result, "takeProfitError": str(exc)}

        # Protect the live position with its stop first. Do not spend time
        # submitting a take-profit or performing optional checks until the
        # exchange confirms an active full-position Mark Price stop.
        try:
            stop_result = self.set_position_stop_loss(
                symbol, normalized_side, stop_price, trigger_by="MARK_PRICE"
            )
            if stop_result.get("verified") is not True:
                raise ToobitAPIError("Exchange did not verify an active full-position Mark Price stop")
        except Exception as stop_error:
            try:
                close_result = self.flash_close_position(symbol, normalized_side)
                self.cancel_position_exit_orders(symbol, normalized_side)
            except Exception as close_error:
                raise ToobitAPIError(
                    f"CRITICAL: stop-loss could not be verified and emergency close failed; "
                    f"manual intervention required. stop_error={stop_error}; close_error={close_error}"
                ) from close_error
            return {
                "opened": True, "protected": False, "emergencyClosed": True,
                "stopLossError": str(stop_error), "close": close_result, "entry": entry_result,
            }

        current_mark = self.get_mark_price(symbol)
        target_already_crossed = (
            current_mark >= target_price if normalized_side == "LONG"
            else current_mark <= target_price
        )
        if target_already_crossed:
            try:
                close_result = self.flash_close_position(symbol, normalized_side)
                self.cancel_position_exit_orders(symbol, normalized_side)
            except Exception as close_error:
                raise ToobitAPIError(
                    f"CRITICAL: take-profit target was already crossed after stop protection, "
                    f"but close/cleanup failed; manual account reconciliation required: {close_error}"
                ) from close_error
            return {
                "opened": True, "protected": False, "takeProfitTriggeredImmediately": True,
                "emergencyClosed": True, "takeProfitPrice": target_price,
                "stopLoss": stop_result, "close": close_result, "entry": entry_result,
            }

        try:
            take_profit_result = self.set_position_take_profit(
                symbol, normalized_side, target_price, trigger_by="MARK_PRICE"
            )
            if take_profit_result.get("verified") is not True:
                raise ToobitAPIError("Exchange did not verify the full-position Mark Price take-profit")
            server_clock = self._request("GET", "/api/v1/time")
            opened_at_ms = int(server_clock["serverTime"])
            position_state = create_position_state(
                symbol=symbol, side=normalized_side,
                quantity_contracts=actual_quantity, entry_price=actual_entry,
                opened_at_ms=opened_at_ms, target_roi_percent="100",
                stop_loss_enabled=True,
            )
            state_path = os.getenv("TOOBIT_POSITION_STATE_PATH", ".state/open_position.json")
            save_position_state(state_path, position_state)
        except Exception as tp_error:
            # The stop is already confirmed active. Preserve it while attempting
            # emergency close; never cancel it while any position quantity remains.
            try:
                close_result = self.flash_close_position(symbol, normalized_side)
                self.cancel_position_exit_orders(symbol, normalized_side)
            except Exception as close_error:
                raise ToobitAPIError(
                    f"CRITICAL: take-profit verification failed; the verified stop remains in place "
                    f"unless the position is confirmed flat. tp_error={tp_error}; close_error={close_error}"
                ) from close_error
            return {"opened": True, "protected": False, "emergencyClosed": True,
                    "close": close_result, "takeProfitError": str(tp_error),
                    "stopLoss": stop_result}

        return {
            "opened": True,
            "protected": True,
            "symbol": symbol,
            "side": normalized_side,
            "actualQuantity": actual_quantity,
            "actualEntryPrice": actual_entry,
            "leverage": leverage,
            "stopLossROI": Decimal("-32"),
            "stopLossPrice": stop_price,
            "stopLossTrigger": "MARK_PRICE",
            "takeProfitROI": Decimal("100"),
            "takeProfitPrice": target_price,
            "takeProfitTrigger": "MARK_PRICE",
            "stopLossPlaced": True,
            "takeProfitPlaced": True,
            "stopLossVerification": stop_result,
            "takeProfitVerification": take_profit_result,
            "entry": entry_result,
            "entryReconciliationError": str(entry_error) if entry_error else None,
        }

    def set_max_leverage(self, symbol: str) -> dict[str, Any]:
        """Legacy helper: cap the symbol's highest listed leverage at 30x.

        Strategy entries use size-aware configure_leverage_for_plan instead.
        """
        tiers = self.get_risk_limits(symbol)
        highest = max(tier["maxLeverage"] for tier in tiers)
        selected = min(highest, MAX_BOT_LEVERAGE)
        if selected < MIN_BOT_LEVERAGE:
            raise ToobitAPIError(
                f"{symbol} has no listed leverage at or above the bot minimum "
                f"of {MIN_BOT_LEVERAGE}x"
            )
        result = self.set_leverage(symbol, selected)
        return {
            "symbol": symbol,
            "configuredLeverage": int(result["leverage"]),
            "riskTiers": tiers,
            "note": "The bot caps leverage at 30x; position-size risk tiers may require a lower value.",
        }
