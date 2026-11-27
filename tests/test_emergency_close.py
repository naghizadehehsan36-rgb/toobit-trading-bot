import os
import unittest
from unittest.mock import patch
from toobit.client import ToobitFuturesClient


class StopPreservingCloseTests(unittest.TestCase):
    def setUp(self):
        self.client = ToobitFuturesClient(api_key="key", api_secret="secret")
        self.position = {
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "1",
            "available": "1", "avgPrice": "100", "leverage": "10",
            "marginType": "ISOLATED",
        }
        self.contract = {
            "symbol": "BTC-SWAP-USDT", "status": "TRADING",
            "quoteAsset": "USDT", "inverse": False, "contractMultiplier": "1",
            "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                {"filterType": "LOT_SIZE", "minQty": "0.1", "stepSize": "0.1"},
            ],
            "minTradePrecision": "0.1",
        }
        self.stop = {
            "symbol": "BTC-SWAP-USDT", "positionSide": "LONG",
            "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP",
            "status": "ORDER_NEW", "triggerBy": "MARK_PRICE",
            "stopPrice": "96.8", "orderId": "sl-1",
        }
        self.book = {"t": 100000, "b": [["100", "10"]], "a": [["100.1", "10"]]}

    @patch.dict(os.environ, {"TOOBIT_LIVE_TRADING_ENABLED": "true"})
    def test_close_uses_explicit_close_side_and_cancels_stop_only_after_flat(self):
        with patch.object(self.client, "get_futures_positions", side_effect=[[self.position], []]), \
             patch.object(self.client, "get_open_algo_orders", return_value=[self.stop]) as stops, \
             patch.object(self.client, "get_contract", return_value=self.contract), \
             patch.object(self.client, "get_order_book_snapshot", return_value=(self.book, 100)), \
             patch.object(self.client, "_request", side_effect=[
                 {"orderId": "close-1", "clientOrderId": "bot-close-1", "status": "FILLED"},
                 {"data": {"orderId": "sl-1", "status": "ORDER_CANCELED"}},
             ]) as request:
            result = self.client.close_position_with_ioc_and_preserve_stop(
                "BTC-SWAP-USDT", "LONG", allow_live_close=True,
            )
        self.assertTrue(result["closed"])
        self.assertEqual(result["canceledStops"], ["sl-1"])
        order_args = request.call_args_list[0].args
        self.assertEqual(order_args[1], "/api/v1/futures/order")
        self.assertEqual(order_args[2]["side"], "SELL_CLOSE")
        self.assertEqual(order_args[2]["timeInForce"], "IOC")
        self.assertEqual(order_args[2]["priceType"], "INPUT")
        self.assertEqual(request.call_args_list[1].args[1], "/api/v2/futures/algo-order")
        self.assertEqual(stops.call_count, 2)

    @patch.dict(os.environ, {"TOOBIT_LIVE_TRADING_ENABLED": "true"})
    def test_partial_close_keeps_protective_stop(self):
        with patch.object(self.client, "get_futures_positions", side_effect=[
            [self.position], [self.position], [self.position],
        ]), \
             patch.object(self.client, "get_open_algo_orders", return_value=[self.stop]), \
             patch.object(self.client, "get_contract", return_value=self.contract), \
             patch.object(self.client, "get_order_book_snapshot", return_value=(self.book, 100)), \
             patch.object(self.client, "_request", return_value={
                 "orderId": "close-1", "clientOrderId": "bot-close-1", "status": "CANCELED",
             }) as request:
            with self.assertRaises(Exception):
                self.client.close_position_with_ioc_and_preserve_stop(
                    "BTC-SWAP-USDT", "LONG", allow_live_close=True, max_attempts=1,
                )
        self.assertEqual(request.call_count, 1)
        self.assertEqual(request.call_args.args[1], "/api/v1/futures/order")

    @patch.dict(os.environ, {"TOOBIT_LIVE_TRADING_ENABLED": "false"})
    def test_live_close_gate_prevents_mutation(self):
        with patch.object(self.client, "_request") as request:
            with self.assertRaises(Exception):
                self.client.close_position_with_ioc_and_preserve_stop(
                    "BTC-SWAP-USDT", "LONG", allow_live_close=True,
                )
        request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
