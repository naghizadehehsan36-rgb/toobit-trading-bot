"""Validated read-only Toobit USDT-M market-data endpoints."""
from __future__ import annotations

from typing import Any

from .client import ToobitAPIError, ToobitFuturesClient


class ToobitMarketData:
    """Public market-data facade. It has no order-placement methods."""

    def __init__(self, client: ToobitFuturesClient):
        self.client = client

    def server_time(self) -> int:
        data = self.client._request("GET", "/api/v1/time")
        try:
            value = int(data["serverTime"])
        except (TypeError, KeyError, ValueError) as exc:
            raise ToobitAPIError("Invalid Toobit server-time response") from exc
        if value <= 0:
            raise ToobitAPIError("Toobit server time must be positive")
        return value

    def contract_tickers_24h(self) -> list[dict[str, Any]]:
        data = self.client._request(
            "GET", "/quote/v1/contract/ticker/24hr", {"realtimeInterval": "24h"}
        )
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise ToobitAPIError("Invalid Futures 24h ticker response")
        required = {"s", "t", "qv", "c", "pcp"}
        for row in data:
            if not required.issubset(row):
                raise ToobitAPIError("Futures 24h ticker row is missing required fields")
        return data

    def contract_book_tickers(self) -> list[dict[str, Any]]:
        data = self.client._request("GET", "/quote/v1/contract/ticker/bookTicker")
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise ToobitAPIError("Invalid Futures book-ticker response")
        required = {"s", "t", "b", "bq", "a", "aq"}
        for row in data:
            if not required.issubset(row):
                raise ToobitAPIError("Futures book-ticker row is missing required fields")
        return data

    def klines(
        self, symbol: str, *, interval: str = "5m", limit: int = 700,
        start_time_ms: int | None = None, end_time_ms: int | None = None,
    ) -> list[list]:
        if not symbol or not symbol.strip():
            raise ValueError("symbol is required")
        if interval not in {"5m", "15m", "1h", "12h"}:
            raise ValueError("unsupported strategy interval")
        if not 1 <= limit <= 1000:
            raise ValueError("kline limit must be between 1 and 1000")
        if start_time_ms is None or end_time_ms is None:
            raise ValueError("explicit start_time_ms and end_time_ms are required for historical klines")
        if start_time_ms < 0 or end_time_ms <= start_time_ms:
            raise ValueError("invalid kline time range")
        data = self.client._request(
            "GET", "/quote/v1/klines",
            {
                "symbol": symbol, "interval": interval, "limit": limit,
                "startTime": start_time_ms, "endTime": end_time_ms,
            },
        )
        if not isinstance(data, list):
            raise ToobitAPIError("Invalid Futures kline response")
        return data

    def depth(self, symbol: str, *, limit: int = 100) -> dict[str, Any]:
        if not symbol or not symbol.strip():
            raise ValueError("symbol is required")
        if limit not in {5, 10, 20, 50, 100, 500, 1000}:
            raise ValueError("unsupported order-book depth limit")
        data = self.client._request("GET", "/quote/v1/depth", {"symbol": symbol, "limit": limit})
        if not isinstance(data, dict) or not {"t", "b", "a"}.issubset(data):
            raise ToobitAPIError("Invalid Futures order-book response")
        if not isinstance(data["b"], list) or not isinstance(data["a"], list):
            raise ToobitAPIError("Malformed Futures order-book levels")
        return data

    def funding_rates(self) -> list[dict[str, Any]]:
        data = self.client._request("GET", "/api/v1/futures/fundingRate")
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise ToobitAPIError("Invalid Futures funding-rate response")
        for row in data:
            if not {"symbol", "rate", "period"}.issubset(row):
                raise ToobitAPIError("Funding-rate row is missing symbol, rate, or period")
        return data

    def long_short_ratio(self, symbol: str, *, period: str = "5m") -> dict[str, Any]:
        """Return the latest global account long/short ratio for one futures contract."""
        if not symbol or not symbol.strip():
            raise ValueError("symbol is required")
        if period not in {"5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d"}:
            raise ValueError("unsupported long/short ratio period")
        data = self.client._request(
            "GET", "/quote/v1/globalLongShortAccountRatio",
            {"symbol": symbol, "period": period, "limit": 1},
        )
        if not isinstance(data, list):
            raise ToobitAPIError("Invalid long/short ratio response")
        rows = [row for row in data if isinstance(row, dict) and row.get("symbol") == symbol]
        if len(rows) != 1 or not {"longShortRatio", "longAccount", "shortAccount"}.issubset(rows[0]):
            raise ToobitAPIError("Missing or ambiguous long/short ratio data")
        return rows[0]

    def recent_trades(self, symbol: str, *, limit: int = 60) -> list[dict[str, Any]]:
        """Return recent public trades with maker-side flags for taker-flow analysis."""
        if not symbol or not symbol.strip():
            raise ValueError("symbol is required")
        if not 1 <= limit <= 1000:
            raise ValueError("trade limit must be between 1 and 1000")
        data = self.client._request(
            "GET", "/quote/v1/trades", {"symbol": symbol, "limit": limit}
        )
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise ToobitAPIError("Invalid recent-trades response")
        required = {"p", "q", "t", "ibm"}
        for row in data:
            if not required.issubset(row) or not isinstance(row["ibm"], bool):
                raise ToobitAPIError("Recent-trades row is missing validated price, quantity, time, or maker-side flag")
        return data

    def open_interest(self, symbol: str) -> dict[str, Any]:
        if not symbol or not symbol.strip():
            raise ValueError("symbol is required")
        data = self.client._request("GET", "/quote/v1/openInterest", {"symbol": symbol})
        if not isinstance(data, dict) or not isinstance(data.get("openInterestList"), list):
            raise ToobitAPIError("Invalid open-interest response")
        rows = [row for row in data["openInterestList"] if isinstance(row, dict) and row.get("symbol") == symbol]
        if len(rows) != 1 or "size" not in rows[0]:
            raise ToobitAPIError("Missing or ambiguous open-interest value")
        return rows[0]
