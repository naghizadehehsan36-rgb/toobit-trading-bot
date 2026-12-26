import unittest
from decimal import Decimal
from unittest.mock import Mock
from scripts.run_isolated_strategy_preflight import b_balanced_tier_check, quantity_check


class OrderSizingPreflightTests(unittest.TestCase):
    def setUp(self):
        self.contract = {
            "contractMultiplier": "0.01",
            "minTradePrecision": "0.1",
            "filters": [{"filterType": "LOT_SIZE", "minQty": "0.001", "stepSize": "0.001"}],
        }

    def test_budget_produces_valid_minimum_step_quantity(self):
        result = quantity_check("TEST-SWAP-USDT", self.contract, "100", "2",
                                 signal_active=True, sizing_rule="test")
        self.assertTrue(result["minimum_valid"])
        self.assertEqual(Decimal(result["rounded_quantity"]), Decimal("2"))
        self.assertEqual(Decimal(result["minimum_quantity"]), Decimal("0.1"))

    def test_budget_below_minimum_is_blocked(self):
        contract = {
            "contractMultiplier": "1", "minTradePrecision": "1",
            "filters": [{"filterType": "LOT_SIZE", "minQty": "1", "stepSize": "1"}],
        }
        result = quantity_check("TEST-SWAP-USDT", contract, "100", "99",
                                signal_active=True, sizing_rule="test")
        self.assertFalse(result["minimum_valid"])
        self.assertEqual(Decimal(result["minimum_order_notional_usdt"]), Decimal("100"))

    def test_b_balanced_zero_notional_skips_risk_tier_lookup(self):
        client = Mock()
        result = b_balanced_tier_check(client, "BTC-SWAP-USDT", "50000", "0")
        self.assertEqual(result["risk_tier_check"], "SKIPPED_NO_EXECUTABLE_NOTIONAL")
        self.assertIsNone(result["risk_tier_max_leverage"])
        self.assertIsNone(result["risk_tier_supports_strategy"])
        client.get_leverage_tiers.assert_not_called()

    def test_rounds_down_and_never_upsizes_to_exchange_minimum(self):
        contract = {
            "contractMultiplier": "1", "minTradePrecision": "0.1",
            "filters": [{"filterType": "LOT_SIZE", "minQty": "0.2", "stepSize": "0.1"}],
        }
        result = quantity_check("TEST-SWAP-USDT", contract, "10", "1.99",
                                signal_active=True, sizing_rule="test")
        self.assertEqual(Decimal(result["rounded_quantity"]), Decimal("0.1"))
        self.assertFalse(result["minimum_valid"])
        self.assertTrue(result["would_skip_not_upsize"])


if __name__ == "__main__":
    unittest.main()
