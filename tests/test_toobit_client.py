import unittest
from decimal import Decimal
from unittest.mock import Mock

from toobit.client import ToobitAPIError, ToobitFuturesClient
from toobit.leverage import LeverageTier
from toobit.sizing import PositionPlan


class ToobitFuturesClientTests(unittest.TestCase):
    def setUp(self):
        self.client = ToobitFuturesClient(api_key="test-key", api_secret="test-secret")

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


    def test_set_max_leverage_uses_highest_live_tier_and_confirms_response(self):
        self.client.get_risk_limits = Mock(return_value=[
            {"level": 1, "maxLeverage": 100},
            {"level": 2, "maxLeverage": 50},
        ])
        self.client.set_leverage = Mock(return_value={"symbolId": "BTC-SWAP-USDT", "leverage": 100})
        result = self.client.set_max_leverage("BTC-SWAP-USDT")
        self.client.set_leverage.assert_called_once_with("BTC-SWAP-USDT", 100)
        self.assertEqual(result["configuredLeverage"], 100)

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
                "stopLoss": "49000", "slTriggerBy": "MARK_PRICE",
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
            leverage=5, quantity_contracts=Decimal("1"), notional_usdt=Decimal("100"),
            margin_usdt=Decimal("20"), planned_stop_loss_usdt=Decimal("6.4"),
            stop_roi_percent=Decimal("-32"),
        )
        self.client.get_futures_positions = Mock(return_value=[])
        self.client.get_open_regular_orders = Mock(return_value=[])
        self.client.get_open_algo_orders = Mock(return_value=[])
        self.client.get_account_leverage = Mock(side_effect=[
            {"symbolId": "BTC-SWAP-USDT", "leverage": "2", "marginType": "ISOLATED"},
            {"symbolId": "BTC-SWAP-USDT", "leverage": "5", "marginType": "ISOLATED"},
        ])
        self.client.get_mark_price = Mock(return_value=Decimal("50000"))
        self.client.get_leverage_tiers = Mock(return_value=[
            LeverageTier(Decimal("0"), None, 10)
        ])
        self.client.set_leverage = Mock(return_value={"symbolId": "BTC-SWAP-USDT", "leverage": 5})
        result = self.client.configure_leverage_for_plan("BTC-SWAP-USDT", plan)
        self.assertEqual(result["tierMaximum"], 10)
        self.client.set_leverage.assert_called_once_with("BTC-SWAP-USDT", 5)

    def test_configure_leverage_switches_cross_to_isolated_and_verifies(self):
        plan = PositionPlan(
            leverage=5, quantity_contracts=Decimal("1"), notional_usdt=Decimal("100"),
            margin_usdt=Decimal("20"), planned_stop_loss_usdt=Decimal("6.4"),
            stop_roi_percent=Decimal("-32"),
        )
        self.client.get_futures_positions = Mock(return_value=[])
        self.client.get_open_regular_orders = Mock(return_value=[])
        self.client.get_open_algo_orders = Mock(return_value=[])
        self.client.get_account_leverage = Mock(side_effect=[
            {"symbolId": "BTC-SWAP-USDT", "leverage": "2", "marginType": "CROSS"},
            {"symbolId": "BTC-SWAP-USDT", "leverage": "2", "marginType": "ISOLATED"},
            {"symbolId": "BTC-SWAP-USDT", "leverage": "5", "marginType": "ISOLATED"},
        ])
        self.client._request = Mock(return_value={
            "code": 200, "symbolId": "BTC-SWAP-USDT", "marginType": "ISOLATED"
        })
        self.client.get_mark_price = Mock(return_value=Decimal("50000"))
        self.client.get_leverage_tiers = Mock(return_value=[
            LeverageTier(Decimal("0"), None, 10)
        ])
        self.client.set_leverage = Mock(return_value={
            "symbolId": "BTC-SWAP-USDT", "leverage": 5
        })
        result = self.client.configure_leverage_for_plan("BTC-SWAP-USDT", plan)
        self.client._request.assert_called_once_with(
            "POST", "/api/v1/futures/marginType",
            {"symbol": "BTC-SWAP-USDT", "marginType": "ISOLATED"}, signed=True
        )
        self.assertTrue(result["marginMode"]["changed"])
        self.client.set_leverage.assert_called_once_with("BTC-SWAP-USDT", 5)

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

if __name__ == "__main__":
    unittest.main()