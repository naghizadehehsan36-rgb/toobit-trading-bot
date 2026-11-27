"""Toobit USDT-M Futures API client.

Supports public market data, authenticated account reads, leverage
configuration, Mark Price stop updates, and a reconciled emergency flash-close.
It deliberately has no automatic entry-order workflow. All account mutations
must only be called by an explicitly approved execution workflow.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from datetime import datetime, timezone, timedelta
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from decimal import Decimal

from .leverage import tiers_from_risk_limits
from .sizing import PositionPlan, calculate_position_plan, contract_quantity_rules
from .leverage import select_max_leverage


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

    def configure_leverage_for_plan(self, symbol: str, plan: PositionPlan) -> dict[str, Any]:
        """Apply the plan leverage only after fresh tier and isolated-mode checks."""
        if not isinstance(plan, PositionPlan):
            raise TypeError("plan must be a PositionPlan")
        positions = self.get_futures_positions(symbol=symbol)
        if any(
            row.get("symbol") == symbol and Decimal(str(row.get("position", "0"))) > 0
            for row in positions
        ):
            raise ToobitAPIError("Refusing to change leverage while this contract has an open position")
        account = self.get_account_leverage(symbol)
        if account.get("marginType") != "ISOLATED":
            raise ToobitAPIError("Refusing leverage configuration: contract margin mode is not ISOLATED")
        mark_price = self.get_mark_price(symbol)
        tiers = self.get_leverage_tiers(symbol, mark_price)
        allowed = select_max_leverage(symbol, plan.notional_usdt, tiers)
        if plan.leverage > allowed:
            raise ToobitAPIError(
                f"Planned leverage {plan.leverage} exceeds current tier maximum {allowed}"
            )
        changed = self.set_leverage(symbol, plan.leverage)
        confirmed = self.get_account_leverage(symbol)
        if int(confirmed["leverage"]) != plan.leverage or confirmed["marginType"] != "ISOLATED":
            raise ToobitAPIError("Leverage or isolated margin mode read-back did not match the plan")
        return {"configured": changed, "confirmed": confirmed, "tierMaximum": allowed}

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

        result = self._request(
            "POST",
            "/api/v1/futures/position/trading-stop",
            {
                "symbol": symbol,
                "side": normalized_side,
                "stopLoss": str(stop_price),
                "slTriggerBy": "MARK_PRICE",
            },
            signed=True,
        )
        if not isinstance(result, dict):
            raise ToobitAPIError("Unexpected trading-stop response")
        if result.get("symbol") != symbol or result.get("side") != normalized_side:
            raise ToobitAPIError("Toobit response does not match the requested position")
        try:
            response_stop = Decimal(str(result.get("stopLoss", "")))
        except Exception as exc:
            raise ToobitAPIError("Toobit response has no valid stop-loss price") from exc
        if response_stop != price:
            raise ToobitAPIError("Toobit response does not confirm the requested stop-loss price")
        if result.get("slTriggerBy") != "MARK_PRICE":
            raise ToobitAPIError("Toobit response does not confirm MARK_PRICE stop triggering")

        # A successful POST is not proof that the stop is active. Read the
        # exchange's effective TP/SL orders and reconcile status and coverage.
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
                if configured_qty == 0 or configured_qty >= position_quantity:
                    verified.append(order)
        if len(verified) != 1:
            raise ToobitAPIError(
                "Stop POST returned, but exactly one active Mark Price stop covering the full position "
                "could not be verified in open TP/SL orders"
            )
        return {"exchangeResponse": result, "verifiedOrder": verified[0], "verified": True}

    def get_risk_limits(self, symbol: str) -> list[dict[str, Any]]:
        self.get_contract(symbol)
        data = self._request("GET", "/api/v1/futures/riskLimits", {"symbol": symbol})
        if not isinstance(data, list) or not data:
            raise ToobitAPIError(f"No risk-limit tiers returned for {symbol}; refusing to guess leverage")
        tiers: list[dict[str, Any]] = []
        for row in data:
            try:
                level = int(row["level"])
                max_leverage = int(row["maxLeverage"])
                quantity = str(row["quantity"])
                initial_margin = str(row["initialMargin"])
                maintenance_margin = str(row["maintainMargin"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ToobitAPIError(f"Malformed risk tier for {symbol}: {row!r}") from exc
            if level < 1 or max_leverage < 1:
                raise ToobitAPIError(f"Invalid risk tier for {symbol}: {row!r}")
            tiers.append({"level": level, "quantity": quantity, "maxLeverage": max_leverage, "initialMargin": initial_margin, "maintainMargin": maintenance_margin})
        return sorted(tiers, key=lambda tier: tier["level"])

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

    def set_max_leverage(self, symbol: str) -> dict[str, Any]:
        """Set the highest leverage listed in current symbol risk tiers.

        This is the contract tier maximum, not a promise that the same
        leverage is permitted for every position size. Toobit can impose
        a lower tier as position exposure increases.
        """
        tiers = self.get_risk_limits(symbol)
        highest = max(tier["maxLeverage"] for tier in tiers)
        result = self.set_leverage(symbol, highest)
        return {"symbol": symbol, "configuredLeverage": int(result["leverage"]), "riskTiers": tiers, "note": "Larger position exposure may require a lower leverage tier."}
