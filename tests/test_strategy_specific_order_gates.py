from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
import os

from toobit.client import ToobitFuturesClient


def test_strategy_ioc_can_follow_donchian_cross_margin_without_global_daily_lock(monkeypatch):
    monkeypatch.setenv("TOOBIT_LIVE_TRADING_ENABLED", "true")
    client = ToobitFuturesClient(api_key="test-key", api_secret="test-secret")
    client.get_contract = lambda symbol: {
        "symbol": symbol, "quoteAsset": "USDT", "inverse": False,
        "contractMultiplier": "1",
        "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.1",
                     "minPrice": "0.1", "maxPrice": "1000000"}],
    }
    client.get_order_book_snapshot = lambda symbol, limit=100: (
        {"t": 1, "b": [["99.9", "100"]], "a": [["100", "100"]]}, 20.0
    )
    client.get_account_leverage = lambda symbol: {"symbolId": symbol, "leverage": 20, "marginType": "CROSS"}
    client.get_futures_positions = lambda: []
    client.get_open_regular_orders = lambda symbol=None: []
    client.get_open_algo_orders = lambda symbol=None, stop_category="STOP_PROFIT_LOSS": []
    client._request = lambda *args, **kwargs: {"code": 200, "data": {}}
    client.get_regular_order = lambda **kwargs: {
        "symbol": "BTC-SWAP-USDT", "clientOrderId": kwargs["client_order_id"],
        "side": "BUY", "positionSide": "LONG", "timeInForce": "IOC",
        "type": "LIMIT", "status": "FILLED", "origQty": "1",
        "executedQty": "1", "avgPrice": "100", "price": "100",
    }
    with patch("toobit.client.contract_quantity_rules", return_value=(Decimal("0.1"), Decimal("0.1"))), \
         patch("toobit.client.build_ioc_limit_plan", return_value=SimpleNamespace(
             exchange_side="BUY", position_side="LONG", side="LONG",
             limit_price=Decimal("100"),
         )), \
         patch.object(client, "get_daily_risk_snapshot") as daily:
        result = client.place_ioc_limit_order(
            symbol="BTC-SWAP-USDT", side="LONG",
            quantity_contracts=Decimal("1"),
            planned_total_risk_usdt=None, allow_live_order=True,
            enforce_daily_loss_limit=False, require_isolated_margin=False,
        )
    daily.assert_not_called()
    assert result["status"] == "FILLED"
    assert result["executedQuantity"] == Decimal("1")


def test_strategy_ioc_keeps_isolated_margin_gate_by_default(monkeypatch):
    monkeypatch.setenv("TOOBIT_LIVE_TRADING_ENABLED", "true")
    client = ToobitFuturesClient(api_key="test-key", api_secret="test-secret")
    client.get_contract = lambda symbol: {
        "symbol": symbol, "quoteAsset": "USDT", "inverse": False,
        "contractMultiplier": "1",
        "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.1",
                     "minPrice": "0.1", "maxPrice": "1000000"}],
    }
    client.get_order_book_snapshot = lambda symbol, limit=100: (
        {"t": 1, "b": [["99.9", "100"]], "a": [["100", "100"]]}, 20.0
    )
    client.get_account_leverage = lambda symbol: {"symbolId": symbol, "leverage": 20, "marginType": "CROSS"}
    with patch("toobit.client.contract_quantity_rules", return_value=(Decimal("0.1"), Decimal("0.1"))), \
         patch("toobit.client.build_ioc_limit_plan", return_value=SimpleNamespace(
             exchange_side="BUY", position_side="LONG", side="LONG",
             limit_price=Decimal("100"),
         )):
        try:
            client.place_ioc_limit_order(
                symbol="BTC-SWAP-USDT", side="LONG",
                quantity_contracts=Decimal("1"),
                planned_total_risk_usdt=None, allow_live_order=True,
                enforce_daily_loss_limit=False,
            )
        except Exception as exc:
            assert "ISOLATED" in str(exc)
        else:
            raise AssertionError("Default isolated-margin gate must remain enabled")
