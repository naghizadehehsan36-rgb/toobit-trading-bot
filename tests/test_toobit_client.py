import unittest
from unittest.mock import Mock

from toobit.client import ToobitAPIError, ToobitFuturesClient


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

    def test_set_leverage_rejects_non_positive_values(self):
        with self.assertRaises(ValueError):
            self.client.set_leverage("BTC-SWAP-USDT", 0)

if __name__ == "__main__":
    unittest.main()