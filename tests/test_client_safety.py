import unittest
from unittest.mock import patch

from toobit.client import ToobitFuturesClient


class ClientSafetyTests(unittest.TestCase):
    def setUp(self):
        self.client = ToobitFuturesClient(api_key="x", api_secret="y")

    def test_commission_rates_are_decimal_and_validated(self):
        with patch.object(self.client, "_request", return_value={
            "openMakerFee": "0.0001", "openTakerFee": "0.0002",
            "closeMakerFee": "0.0003", "closeTakerFee": "0.0004",
        }) as request:
            rates = self.client.get_commission_rates("BTC-SWAP-USDT")
        self.assertEqual(str(rates["openTakerFee"]), "0.0002")
        self.assertTrue(request.call_args.kwargs["signed"])

    def test_commission_rate_missing_field_fails_closed(self):
        with patch.object(self.client, "_request", return_value={"openTakerFee": "0.001"}):
            with self.assertRaises(Exception):
                self.client.get_commission_rates("BTC-SWAP-USDT")

    def test_daily_risk_snapshot_includes_pnl_fees_funding_and_open_unrealized(self):
        timestamp = 1_800_000_000_000
        flows = [
            {"created": str(timestamp), "coin": "USDT", "flowType": "PNL", "change": "0.2"},
            {"created": str(timestamp), "coin": "USDT", "flowType": "FEE", "change": "-0.01"},
            {"created": str(timestamp), "coin": "USDT", "flowType": "FUNDING_SETTLEMENT", "change": "-0.02"},
        ]
        positions = [{
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "1",
            "unrealizedPnL": "-0.3",
        }]
        with patch.object(self.client, "get_balance_flows", return_value=flows), \
             patch.object(self.client, "get_futures_positions", return_value=positions):
            snapshot = self.client.get_daily_risk_snapshot(timestamp_ms=timestamp)
        self.assertEqual(str(snapshot["realized_pnl_usdt"]), "0.2")
        self.assertEqual(str(snapshot["unrealized_pnl_usdt"]), "-0.3")
        self.assertEqual(str(snapshot["fees_usdt"]), "0.01")
        self.assertEqual(str(snapshot["funding_paid_usdt"]), "0.02")

    def test_daily_risk_snapshot_refuses_unpaginated_partial_data(self):
        with patch.object(self.client, "get_balance_flows", return_value=[{}] * 1000):
            with self.assertRaises(Exception):
                self.client.get_daily_risk_snapshot(timestamp_ms=1_800_000_000_000)

    def test_emergency_close_requires_isolated_position_and_verifies_flat(self):
        position = {
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "1",
            "available": "1", "avgPrice": "100", "leverage": "2",
            "marginType": "ISOLATED",
        }
        with patch.object(self.client, "get_futures_positions", side_effect=[[position], []]), \
             patch.object(self.client, "_request", return_value={"orderId": "123"}):
            result = self.client.flash_close_position("BTC-SWAP-USDT", "LONG")
        self.assertTrue(result["closed"])
        self.assertEqual(result["orderId"], "123")

    def test_emergency_close_refuses_cross_margin(self):
        position = {
            "symbol": "BTC-SWAP-USDT", "side": "SHORT", "position": "1",
            "available": "1", "avgPrice": "100", "leverage": "2",
            "marginType": "CROSSED",
        }
        with patch.object(self.client, "get_futures_positions", return_value=[position]), \
             patch.object(self.client, "_request") as request:
            with self.assertRaises(Exception):
                self.client.flash_close_position("BTC-SWAP-USDT", "SHORT")
        request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
