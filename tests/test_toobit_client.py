import unittest
from decimal import Decimal
from unittest.mock import Mock

from toobit.client import ToobitAPIError, ToobitFuturesClient
from toobit.leverage import LeverageTier
from toobit.sizing import PositionPlan


class ToobitFuturesClientTests(unittest.TestCase):
    def setUp(self):
        self.client = ToobitFuturesClient(api_key="test-key", api_secret="test-secret")


    def test_get_regular_order_includes_usdt_category(self):
        self.client._request = Mock(return_value={
            "data": {"symbol": "BTC-SWAP-USDT", "clientOrderId": "bot-test"}
        })
        result = self.client.get_regular_order(client_order_id="bot-test")
        self.client._request.assert_called_once_with(
            "GET", "/api/v2/futures/order",
            {"origClientOrderId": "bot-test", "category": "USDT"}, signed=True
        )
        self.assertEqual(result["clientOrderId"], "bot-test")

    def test_ioc_entry_posts_signed_query_parameters_not_json_body(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        import os

        self.client.get_daily_risk_snapshot = Mock(return_value={
            "realized_pnl_usdt": Decimal("0"),
            "unrealized_pnl_usdt": Decimal("0"),
            "fees_usdt": Decimal("0"),
            "funding_paid_usdt": Decimal("0"),
        })
        contract = {
            "quoteAsset": "USDT", "inverse": False,
            "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.1",
                         "minPrice": "0.1", "maxPrice": "1000000"}],
            "contractMultiplier": "1",
        }
        self.client.get_contract = Mock(return_value=contract)
        self.client.get_order_book_snapshot = Mock(return_value=(
            {"b": [["99.9", "1000"]], "a": [["100", "1000"]]}, 100
        ))
        self.client.get_account_leverage = Mock(return_value={"marginType": "ISOLATED"})
        self.client.get_futures_positions = Mock(return_value=[])
        self.client.get_open_regular_orders = Mock(return_value=[])
        self.client.get_open_algo_orders = Mock(return_value=[])
        self.client.get_regular_order = Mock(return_value={
            "symbol": "BTC-SWAP-USDT", "clientOrderId": "bot-ioc-test",
            "side": "BUY", "positionSide": "LONG", "timeInForce": "IOC",
            "type": "LIMIT", "status": "CANCELED", "origQty": "1",
            "executedQty": "0", "avgPrice": "0", "price": "100",
        })
        plan = SimpleNamespace(
            exchange_side="BUY", position_side="LONG", limit_price=Decimal("100"),
            side="LONG",
        )
        with patch.dict(os.environ, {"TOOBIT_LIVE_TRADING_ENABLED": "true"}), patch("toobit.client.contract_quantity_rules", return_value=(Decimal("1"), Decimal("1"))), patch("toobit.client.build_ioc_limit_plan", return_value=plan), patch("toobit.client.uuid.uuid4") as uuid4, patch("toobit.client.time.monotonic", side_effect=[0, 0, 0.2]):
            uuid4.return_value.hex = "test"
            self.client._request = Mock(return_value={"code": 200, "data": {}})
            result = self.client.place_ioc_limit_order(
                symbol="BTC-SWAP-USDT", side="LONG", quantity_contracts="1",
                planned_total_risk_usdt="1", allow_live_order=True,
            )
        self.client._request.assert_called_once()
        args, kwargs = self.client._request.call_args
        self.assertEqual(args[0:2], ("POST", "/api/v2/futures/order"))
        self.assertEqual(args[2]["symbol"], "BTC-SWAP-USDT")
        self.assertEqual(args[2]["category"], "USDT")
        self.assertTrue(kwargs["signed"])
        self.assertEqual(result["executedQuantity"], Decimal("0"))

    def test_get_risk_limits_validates_and_sorts_tiers(self):
        self.client.get_contract = Mock(return_value={"symbol": "BTC-SWAP-USDT"})
        self.client._request = Mock(return_value=[
            {"level": 2, "quantity": "2000000", "maxLeverage": 50, "initialMargin": "0.02", "maintainMargin": "0.01"},
            {"level": 1, "quantity": "1000000", "maxLeverage": 100, "initialMargin": "0.01", "maintainMargin": "0.005"},
        ])
        tiers = self.client.get_risk_limits("BTC-SWAP-USDT")
        self.assertEqual([tier["level"] for tier in tiers], [1, 2])
        self.assertEqual(tiers[0]["maxLeverage"], 100)

    def test_missing_risk_limits_fails_closed(self):
        self.client.get_contract = Mock(return_value={"symbol": "NEW-SWAP-USDT"})
        self.client._request = Mock(return_value=[])
        with self.assertRaises(ToobitAPIError):
            self.client.get_risk_limits("NEW-SWAP-USDT")

    def test_get_risk_limits_accepts_exchange_value_schema(self):
        self.client.get_contract = Mock(return_value={"symbol": "EVAA-SWAP-USDT"})
        self.client._request = Mock(return_value=[
            {"level": 1, "value": "10000.0", "maxLeverage": 10,
             "initialMargin": "0.1", "maintainMargin": "0.05"},
        ])
        tiers = self.client.get_risk_limits("EVAA-SWAP-USDT")
        self.assertEqual(tiers[0]["value"], "10000.0")
        self.assertNotIn("quantity", tiers[0])

    def test_get_risk_limits_rejects_mixed_boundary_schemas(self):
        self.client.get_contract = Mock(return_value={"symbol": "EVAA-SWAP-USDT"})
        self.client._request = Mock(return_value=[
            {"level": 1, "quantity": "100", "maxLeverage": 10,
             "initialMargin": "0.1", "maintainMargin": "0.05"},
            {"level": 2, "value": "10000", "maxLeverage": 5,
             "initialMargin": "0.2", "maintainMargin": "0.1"},
        ])
        with self.assertRaises(ToobitAPIError):
            self.client.get_risk_limits("EVAA-SWAP-USDT")


    def test_set_max_leverage_caps_at_30(self):
        self.client.get_risk_limits = Mock(return_value=[
            {"level": 1, "maxLeverage": 100},
            {"level": 2, "maxLeverage": 50},
        ])
        self.client.set_leverage = Mock(return_value={"symbolId": "BTC-SWAP-USDT", "leverage": 30})
        result = self.client.set_max_leverage("BTC-SWAP-USDT")
        self.client.set_leverage.assert_called_once_with("BTC-SWAP-USDT", 30)
        self.assertEqual(result["configuredLeverage"], 30)

    def test_set_max_leverage_rejects_symbols_below_10(self):
        self.client.get_risk_limits = Mock(return_value=[
            {"level": 1, "maxLeverage": 5},
        ])
        self.client.set_leverage = Mock()
        with self.assertRaisesRegex(ToobitAPIError, "bot minimum of 10x"):
            self.client.set_max_leverage("LOW-SWAP-USDT")
        self.client.set_leverage.assert_not_called()

    def test_configure_leverage_for_plan_enforces_policy_selected_leverage(self):
        self.client._assert_no_open_contract_activity = Mock()
        self.client.ensure_isolated_margin = Mock(return_value={"marginType": "ISOLATED"})
        self.client.get_mark_price = Mock(return_value=Decimal("100"))
        self.client.get_leverage_tiers = Mock(return_value=[
            LeverageTier(Decimal("0"), None, 100),
        ])
        self.client.set_leverage = Mock(return_value={"symbolId": "BTC-SWAP-USDT", "leverage": 30})
        self.client.get_account_leverage = Mock(return_value={
            "symbolId": "BTC-SWAP-USDT", "leverage": "30", "marginType": "ISOLATED",
        })
        plan = PositionPlan(
            leverage=30, quantity_contracts=Decimal("100"),
            notional_usdt=Decimal("100"), margin_usdt=Decimal("2.5"),
            planned_stop_loss_usdt=Decimal("0.8"), stop_roi_percent=Decimal("-32"),
        )
        result = self.client.configure_leverage_for_plan("BTC-SWAP-USDT", plan)
        self.client.set_leverage.assert_called_once_with("BTC-SWAP-USDT", 30)
        self.assertEqual(result["policySelectedLeverage"], 30)
        self.assertEqual(result["policyMaximumLeverage"], 30)

    def test_configure_leverage_for_plan_refuses_leverage_above_policy(self):
        self.client._assert_no_open_contract_activity = Mock()
        self.client.ensure_isolated_margin = Mock(return_value={"marginType": "ISOLATED"})
        self.client.get_mark_price = Mock(return_value=Decimal("100"))
        self.client.get_leverage_tiers = Mock(return_value=[
            LeverageTier(Decimal("0"), None, 100),
        ])
        self.client.set_leverage = Mock()
        plan = PositionPlan(
            leverage=31, quantity_contracts=Decimal("100"),
            notional_usdt=Decimal("100"), margin_usdt=Decimal("2"),
            planned_stop_loss_usdt=Decimal("0.64"), stop_roi_percent=Decimal("-32"),
        )
        with self.assertRaisesRegex(ToobitAPIError, "does not match the policy-selected 30x"):
            self.client.configure_leverage_for_plan("BTC-SWAP-USDT", plan)
        self.client.set_leverage.assert_not_called()

    def test_get_futures_balance_uses_signed_read_endpoint(self):
        self.client._request = Mock(return_value=[{"coin": "USDT", "availableBalance": "0"}])
        result = self.client.get_futures_balance()
        self.client._request.assert_called_once_with("GET", "/api/v1/futures/balance", signed=True)
        self.assertEqual(result[0]["coin"], "USDT")

    def test_get_futures_positions_uses_signed_read_endpoint(self):
        row = {
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "1",
            "available": "1", "avgPrice": "50000", "leverage": "2",
            "marginType": "ISOLATED",
        }
        self.client._request = Mock(return_value=[row])
        result = self.client.get_futures_positions("BTC-SWAP-USDT", "long")
        self.client._request.assert_called_once_with(
            "GET", "/api/v1/futures/positions",
            {"symbol": "BTC-SWAP-USDT", "side": "LONG"}, signed=True
        )
        self.assertEqual(result, [row])

    def test_set_position_stop_loss_requires_open_position_and_mark_price(self):
        self.client.get_futures_positions = Mock(return_value=[{
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "1",
            "available": "1", "avgPrice": "50000", "leverage": "2",
            "marginType": "ISOLATED",
        }])
        self.client.get_mark_price = Mock(return_value=Decimal("50000"))
        self.client.get_open_algo_orders = Mock(return_value=[{
            "symbol": "BTC-SWAP-USDT", "positionSide": "LONG", "stopOrderType": "STOP_LOSS",
            "stopType": "FIXED_STOP", "status": "ORDER_NEW", "triggerBy": "MARK_PRICE",
            "stopPrice": "49000", "origQty": "1",
        }])
        response = {
            "symbol": "BTC-SWAP-USDT", "side": "LONG",
            "stopLoss": "49000", "slTriggerBy": "MARK_PRICE",
        }
        self.client._request = Mock(return_value=response)
        result = self.client.set_position_stop_loss(
            "BTC-SWAP-USDT", "LONG", "49000"
        )
        self.assertTrue(result["verified"])
        self.assertEqual(result["exchangeResponse"], response)
        self.client.get_open_algo_orders.assert_called_once_with(
            "BTC-SWAP-USDT", stop_category="STOP_PROFIT_LOSS"
        )
        self.client._request.assert_called_once_with(
            "POST", "/api/v1/futures/position/trading-stop",
            {
                "symbol": "BTC-SWAP-USDT", "side": "LONG",
                "stopLoss": "49000", "slTriggerBy": "MARK_PRICE", "slSize": "0",
            },
            signed=True,
        )

    def test_set_position_stop_loss_refuses_cross_margin_position(self):
        self.client.get_futures_positions = Mock(return_value=[{
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "1",
            "available": "1", "avgPrice": "50000", "leverage": "2",
            "marginType": "CROSS",
        }])
        self.client._request = Mock()
        with self.assertRaises(ToobitAPIError):
            self.client.set_position_stop_loss("BTC-SWAP-USDT", "LONG", "49000")
        self.client._request.assert_not_called()

    def test_set_position_stop_loss_refuses_wrong_side_of_mark_price(self):
        self.client.get_futures_positions = Mock(return_value=[{
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "1",
            "available": "1", "avgPrice": "50000", "leverage": "2",
            "marginType": "ISOLATED",
        }])
        self.client.get_mark_price = Mock(return_value=Decimal("48000"))
        self.client._request = Mock()
        with self.assertRaises(ValueError):
            self.client.set_position_stop_loss("BTC-SWAP-USDT", "LONG", "49000")
        self.client._request.assert_not_called()

    def test_set_position_stop_loss_refuses_missing_position(self):
        self.client.get_futures_positions = Mock(return_value=[])
        self.client._request = Mock()
        with self.assertRaises(ToobitAPIError):
            self.client.set_position_stop_loss("BTC-SWAP-USDT", "LONG", "49000")
        self.client._request.assert_not_called()

    def test_set_position_stop_loss_rejects_non_mark_trigger(self):
        with self.assertRaises(ValueError):
            self.client.set_position_stop_loss(
                "BTC-SWAP-USDT", "LONG", "49000", trigger_by="CONTRACT_PRICE"
            )

    def test_configure_leverage_for_plan_checks_tier_and_reads_back_isolated(self):
        plan = PositionPlan(
            leverage=10, quantity_contracts=Decimal("1"), notional_usdt=Decimal("100"),
            margin_usdt=Decimal("10"), planned_stop_loss_usdt=Decimal("3.2"),
            stop_roi_percent=Decimal("-32"),
        )
        self.client.get_futures_positions = Mock(return_value=[])
        self.client.get_open_regular_orders = Mock(return_value=[])
        self.client.get_open_algo_orders = Mock(return_value=[])
        self.client.get_account_leverage = Mock(side_effect=[
            {"symbolId": "BTC-SWAP-USDT", "leverage": "2", "marginType": "ISOLATED"},
            {"symbolId": "BTC-SWAP-USDT", "leverage": "10", "marginType": "ISOLATED"},
        ])
        self.client.get_mark_price = Mock(return_value=Decimal("50000"))
        self.client.get_leverage_tiers = Mock(return_value=[
            LeverageTier(Decimal("0"), None, 10)
        ])
        self.client.set_leverage = Mock(return_value={"symbolId": "BTC-SWAP-USDT", "leverage": 10})
        result = self.client.configure_leverage_for_plan("BTC-SWAP-USDT", plan)
        self.assertEqual(result["tierMaximum"], 10)
        self.client.set_leverage.assert_called_once_with("BTC-SWAP-USDT", 10)

    def test_configure_leverage_switches_cross_to_isolated_and_verifies(self):
        plan = PositionPlan(
            leverage=10, quantity_contracts=Decimal("1"), notional_usdt=Decimal("100"),
            margin_usdt=Decimal("10"), planned_stop_loss_usdt=Decimal("3.2"),
            stop_roi_percent=Decimal("-32"),
        )
        self.client.get_futures_positions = Mock(return_value=[])
        self.client.get_open_regular_orders = Mock(return_value=[])
        self.client.get_open_algo_orders = Mock(return_value=[])
        self.client.get_account_leverage = Mock(side_effect=[
            {"symbolId": "BTC-SWAP-USDT", "leverage": "2", "marginType": "CROSS"},
            {"symbolId": "BTC-SWAP-USDT", "leverage": "2", "marginType": "ISOLATED"},
            {"symbolId": "BTC-SWAP-USDT", "leverage": "10", "marginType": "ISOLATED"},
        ])
        self.client._request = Mock(return_value={
            "code": 200, "symbolId": "BTC-SWAP-USDT", "marginType": "ISOLATED"
        })
        self.client.get_mark_price = Mock(return_value=Decimal("50000"))
        self.client.get_leverage_tiers = Mock(return_value=[
            LeverageTier(Decimal("0"), None, 10)
        ])
        self.client.set_leverage = Mock(return_value={
            "symbolId": "BTC-SWAP-USDT", "leverage": 10
        })
        result = self.client.configure_leverage_for_plan("BTC-SWAP-USDT", plan)
        self.client._request.assert_called_once_with(
            "POST", "/api/v1/futures/marginType",
            {"symbol": "BTC-SWAP-USDT", "marginType": "ISOLATED"}, signed=True
        )
        self.assertTrue(result["marginMode"]["changed"])
        self.client.set_leverage.assert_called_once_with("BTC-SWAP-USDT", 10)

    def test_cross_margin_switch_refuses_open_orders_without_posting(self):
        self.client.get_account_leverage = Mock(return_value={
            "symbolId": "BTC-SWAP-USDT", "leverage": "2", "marginType": "CROSS"
        })
        self.client.get_futures_positions = Mock(return_value=[])
        self.client.get_open_regular_orders = Mock(return_value=[{"orderId": "123"}])
        self.client._request = Mock()
        with self.assertRaises(ToobitAPIError):
            self.client.ensure_isolated_margin("BTC-SWAP-USDT")
        self.client._request.assert_not_called()

    def test_cross_margin_switch_rejects_unconfirmed_exchange_response(self):
        self.client.get_account_leverage = Mock(return_value={
            "symbolId": "BTC-SWAP-USDT", "leverage": "2", "marginType": "CROSS"
        })
        self.client.get_futures_positions = Mock(return_value=[])
        self.client.get_open_regular_orders = Mock(return_value=[])
        self.client.get_open_algo_orders = Mock(return_value=[])
        self.client._request = Mock(return_value={
            "code": 200, "symbolId": "BTC-SWAP-USDT", "marginType": "CROSS"
        })
        with self.assertRaises(ToobitAPIError):
            self.client.ensure_isolated_margin("BTC-SWAP-USDT")

    def test_set_leverage_rejects_non_positive_values(self):
        with self.assertRaises(ValueError):
            self.client.set_leverage("BTC-SWAP-USDT", 0)

    def test_set_position_take_profit_verifies_full_position_mark_price_order(self):
        self.client.get_futures_positions = Mock(return_value=[{
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "2",
            "marginType": "ISOLATED",
        }])
        self.client.get_mark_price = Mock(return_value=Decimal("100"))
        self.client.get_open_algo_orders = Mock(return_value=[{
            "symbol": "BTC-SWAP-USDT", "positionSide": "LONG",
            "stopOrderType": "TAKE_PROFIT", "stopType": "FIXED_STOP",
            "status": "ORDER_NEW", "triggerBy": "MARK_PRICE",
            "stopPrice": "104", "origQty": "0",
        }])
        response = {
            "symbol": "BTC-SWAP-USDT", "side": "LONG",
            "takeProfit": "104", "tpTriggerBy": "MARK_PRICE", "tpSize": "0",
        }
        self.client._request = Mock(return_value=response)
        result = self.client.set_position_take_profit("BTC-SWAP-USDT", "LONG", "104")
        self.assertTrue(result["verified"])
        self.client._request.assert_called_once_with(
            "POST", "/api/v1/futures/position/trading-stop",
            {"symbol": "BTC-SWAP-USDT", "side": "LONG",
             "takeProfit": "104", "tpTriggerBy": "MARK_PRICE", "tpSize": "0"},
            signed=True,
        )

    def test_set_position_exit_orders_sets_and_verifies_full_position_sl_and_tp(self):
        self.client.get_futures_positions = Mock(return_value=[{
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "2",
            "marginType": "ISOLATED",
        }])
        self.client.get_mark_price = Mock(return_value=Decimal("100"))
        self.client.get_open_algo_orders = Mock(return_value=[
            {
                "symbol": "BTC-SWAP-USDT", "positionSide": "LONG",
                "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP",
                "status": "ORDER_NEW", "triggerBy": "MARK_PRICE",
                "stopPrice": "96.8", "origQty": "0",
            },
            {
                "symbol": "BTC-SWAP-USDT", "positionSide": "LONG",
                "stopOrderType": "TAKE_PROFIT", "stopType": "FIXED_STOP",
                "status": "ORDER_NEW", "triggerBy": "MARK_PRICE",
                "stopPrice": "110", "origQty": "0",
            },
        ])
        response = {
            "symbol": "BTC-SWAP-USDT", "side": "LONG",
            "stopLoss": "96.8", "slTriggerBy": "MARK_PRICE", "slSize": "0",
            "takeProfit": "110", "tpTriggerBy": "MARK_PRICE", "tpSize": "0",
        }
        self.client._request = Mock(return_value=response)
        result = self.client.set_position_exit_orders("BTC-SWAP-USDT", "LONG", "96.8", "110")
        self.assertTrue(result["verified"])
        self.assertEqual(result["exchangeResponse"], response)
        self.client._request.assert_called_once_with(
            "POST", "/api/v1/futures/position/trading-stop",
            {
                "symbol": "BTC-SWAP-USDT", "side": "LONG",
                "stopLoss": "96.8", "slTriggerBy": "MARK_PRICE", "slSize": "0",
                "takeProfit": "110", "tpTriggerBy": "MARK_PRICE", "tpSize": "0",
            },
            signed=True,
        )

    def test_set_position_take_profit_refuses_crossed_target(self):
        self.client.get_futures_positions = Mock(return_value=[{
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "1",
            "marginType": "ISOLATED",
        }])
        self.client.get_mark_price = Mock(return_value=Decimal("105"))
        self.client._request = Mock()
        with self.assertRaises(ValueError):
            self.client.set_position_take_profit("BTC-SWAP-USDT", "LONG", "104")
        self.client._request.assert_not_called()

    def test_b_balanced_exact_leverage_checks_tier_and_preserves_margin_mode(self):
        self.client.get_contract = Mock(return_value={"contractMultiplier": "1", "quoteAsset": "USDT", "inverse": False, "status": "TRADING"})
        self.client.get_mark_price = Mock(return_value=Decimal("100"))
        self.client.get_risk_limits = Mock(return_value=[
            {"level": 1, "quantity": "1000", "maxLeverage": 20,
             "initialMargin": "0.05", "maintainMargin": "0.01"},
        ])
        self.client.get_account_leverage = Mock(side_effect=[
            {"symbolId": "BTC-SWAP-USDT", "leverage": "10", "marginType": "CROSS"},
            {"symbolId": "BTC-SWAP-USDT", "leverage": "3", "marginType": "CROSS"},
        ])
        self.client._assert_no_open_contract_activity = Mock()
        self.client.ensure_isolated_margin = Mock()
        self.client.set_leverage = Mock(return_value={"symbolId": "BTC-SWAP-USDT", "leverage": 3})
        result = self.client.configure_strategy_leverage(
            "BTC-SWAP-USDT", 3, Decimal("2000")
        )
        self.assertEqual(result["configured_leverage"], 3)
        self.assertEqual(result["margin_mode_preserved"], "CROSS")
        self.client.set_leverage.assert_called_once_with("BTC-SWAP-USDT", 3)
        self.client.ensure_isolated_margin.assert_not_called()

    def test_b_balanced_market_entry_uses_market_order_without_generic_daily_gate(self):
        import os
        from unittest.mock import patch
        self.client.get_contract = Mock(return_value={
            "contractMultiplier": "1", "minTradePrecision": "0.001",
            "quoteAsset": "USDT", "inverse": False, "status": "TRADING",
            "filters": [{"filterType": "LOT_SIZE", "minQty": "0.001", "stepSize": "0.001"}],
        })
        self.client.get_account_leverage = Mock(return_value={"leverage": "3", "marginType": "CROSS"})
        self.client.get_mark_price = Mock(return_value=Decimal("100"))
        self.client.get_risk_limits = Mock(return_value=[
            {"level": 1, "quantity": "1000", "maxLeverage": 20,
             "initialMargin": "0.05", "maintainMargin": "0.01"},
        ])
        self.client.get_futures_positions = Mock(return_value=[])
        self.client.get_open_regular_orders = Mock(return_value=[])
        self.client.get_open_algo_orders = Mock(return_value=[])
        self.client.get_daily_risk_snapshot = Mock()
        self.client.get_regular_order = Mock(return_value={
            "symbol": "BTC-SWAP-USDT", "clientOrderId": "b3x-entry-fixed",
            "side": "BUY", "positionSide": "LONG", "type": "MARKET",
            "status": "FILLED", "origQty": "0.1", "executedQty": "0.1", "avgPrice": "100",
        })
        self.client._request = Mock(return_value={"code": 200, "data": {"orderId": "1"}})
        with patch.dict(os.environ, {"TOOBIT_LIVE_TRADING_ENABLED": "true"}), \
             patch("toobit.client.uuid.uuid4") as uuid4:
            uuid4.return_value.hex = "fixed"
            result = self.client.place_b_balanced_market_entry("BTC-SWAP-USDT", "0.1")
        self.assertEqual(result["executedQuantity"], Decimal("0.1"))
        self.client._request.assert_called_once()
        args = self.client._request.call_args.args
        self.assertEqual(args[0:2], ("POST", "/api/v2/futures/order"))
        self.assertEqual(args[2]["type"], "MARKET")
        self.assertEqual(args[2]["positionSide"], "LONG")
        self.assertTrue(self.client._request.call_args.kwargs["signed"])
        self.client.get_daily_risk_snapshot.assert_not_called()

    def test_b_balanced_catastrophe_stop_is_contract_price_stop_market(self):
        import os
        from unittest.mock import patch
        self.client.get_futures_positions = Mock(return_value=[{
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "0.1",
        }])
        self.client.get_order_book_snapshot = Mock(return_value=(
            {"b": [["100", "100"]], "a": [["100.1", "100"]]}, 20
        ))
        self.client.get_contract = Mock(return_value={
            "contractMultiplier": "1", "minTradePrecision": "0.001",
            "filters": [
                {"filterType": "LOT_SIZE", "minQty": "0.001", "stepSize": "0.001"},
                {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
            ],
        })
        self.client._request = Mock(return_value={"code": 200, "data": {"orderId": "9"}})
        self.client.get_open_algo_orders = Mock(return_value=[{
            "symbol": "BTC-SWAP-USDT", "clientOrderId": "b3x-stop-fixed",
            "type": "STOP_MARKET", "positionSide": "LONG", "side": "SELL",
            "status": "ORDER_NEW", "triggerBy": "CONTRACT_PRICE",
            "stopPrice": "97.5", "origQty": "0.1", "orderId": "9",
        }])
        with patch.dict(os.environ, {"TOOBIT_LIVE_TRADING_ENABLED": "true"}), \
             patch("toobit.client.uuid.uuid4") as uuid4:
            uuid4.return_value.hex = "fixed"
            result = self.client.place_b_balanced_catastrophe_stop(
                "BTC-SWAP-USDT", "LONG", "0.1", "97.5"
            )
        self.assertTrue(result["verified"])
        body = self.client._request.call_args.args[2]
        self.assertEqual(body["type"], "STOP_MARKET")
        self.assertEqual(body["triggerBy"], "CONTRACT_PRICE")
        self.assertEqual(body["side"], "SELL")
        self.assertEqual(body["positionSide"], "LONG")

if __name__ == "__main__":
    unittest.main()