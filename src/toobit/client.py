"""Toobit USDT-M Futures API client.

Supports public market data, authenticated balance/position reads, leverage
configuration, and an explicit exchange-side Mark Price stop update. It does
not open or close positions. Stop updates are live account mutations and must
only be called by an explicitly approved execution workflow.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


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

    def set_position_stop_loss(
        self,
        symbol: str,
        side: str,
        stop_price: str | int | float,
        *,
        trigger_by: str = "MARK_PRICE",
    ) -> dict[str, Any]:
        """Set an exchange-side stop for an existing position.

        This method changes a live position's protection. It deliberately
        does not open/close positions. Callers must independently verify the
        returned stop and the resulting open TP/SL order on the exchange.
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
            price = float(stop_price)
        except (TypeError, ValueError) as exc:
            raise ValueError("stop_price must be a positive number") from exc
        if not (price > 0 and price < float("inf")):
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
        if str(result.get("stopLoss", "")) != str(stop_price):
            raise ToobitAPIError("Toobit did not confirm the requested stop-loss price")
        if result.get("slTriggerBy") != "MARK_PRICE":
            raise ToobitAPIError("Toobit did not confirm MARK_PRICE stop triggering")
        return result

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
