import unittest
from decimal import Decimal
from scripts.run_isolated_strategy_preflight import quantity_check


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
