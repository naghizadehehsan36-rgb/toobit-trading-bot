import unittest
from decimal import Decimal
from unittest.mock import patch

from toobit import order_sizing_preflight as preflight


class OrderSizingPreflightTests(unittest.TestCase):
    def test_passes_when_step_rounded_quantity_meets_minimum(self):
        class Client:
            def get_contract(self, symbol):
                return {"symbol": symbol, "status": "TRADING", "inverse": False,
                        "quoteAsset": "USDT", "contractMultiplier": "0.01",
                        "minTradePrecision": "0.1",
                        "filters": [{"filterType": "LOT_SIZE", "minQty": "0.001", "stepSize": "0.001"}]}
            def get_mark_price(self, symbol):
                return Decimal("100")
        row = preflight._check_symbol(Client(), "TEST-SWAP-USDT", Decimal("2"),
                                      signal_active=True, sizing_rule="test")
        self.assertEqual(row["status"], "PASS")
        self.assertEqual(row["planned_quantity_contracts"], "2.0")

    def test_blocks_when_budget_below_exchange_minimum(self):
        class Client:
            def get_contract(self, symbol):
                return {"symbol": symbol, "status": "TRADING", "inverse": False,
                        "quoteAsset": "USDT", "contractMultiplier": "1",
                        "minTradePrecision": "1",
                        "filters": [{"filterType": "LOT_SIZE", "minQty": "1", "stepSize": "1"}]}
            def get_mark_price(self, symbol):
                return Decimal("100")
        row = preflight._check_symbol(Client(), "TEST-SWAP-USDT", Decimal("99"),
                                      signal_active=True, sizing_rule="test")
        self.assertEqual(row["status"], "BLOCKED_MINIMUM_SIZE")
        self.assertEqual(row["minimum_order_notional_usdt"], "100")

    def test_rounds_down_without_upsize_to_minimum(self):
        class Client:
            def get_contract(self, symbol):
                return {"symbol": symbol, "status": "TRADING", "inverse": False,
                        "quoteAsset": "USDT", "contractMultiplier": "1",
                        "minTradePrecision": "0.1",
                        "filters": [{"filterType": "LOT_SIZE", "minQty": "0.2", "stepSize": "0.1"}]}
            def get_mark_price(self, symbol):
                return Decimal("10")
        row = preflight._check_symbol(Client(), "TEST-SWAP-USDT", Decimal("1.99"),
                                      signal_active=True, sizing_rule="test")
        self.assertEqual(row["planned_quantity_contracts"], "0.1")
        self.assertEqual(row["status"], "BLOCKED_MINIMUM_SIZE")


if __name__ == "__main__":
    unittest.main()
