import unittest
from decimal import Decimal
from toobit.leverage import LeverageTier, select_bot_leverage, select_max_leverage

class SelectMaxLeverageTests(unittest.TestCase):
    def setUp(self):
        self.tiers = [
            LeverageTier(Decimal("0"), Decimal("5000"), 100),
            LeverageTier(Decimal("5000"), Decimal("20000"), 50),
            LeverageTier(Decimal("20000"), None, 20),
        ]

    def test_selects_tier_for_position_notional(self):
        self.assertEqual(select_max_leverage("BTC-SWAP-USDT", "2500", self.tiers), 100)
        self.assertEqual(select_max_leverage("BTC-SWAP-USDT", "10000", self.tiers), 50)
        self.assertEqual(select_max_leverage("BTC-SWAP-USDT", "25000", self.tiers), 20)

    def test_rejects_missing_tiers(self):
        with self.assertRaises(ValueError):
            select_max_leverage("NEW-SWAP-USDT", "100", [])

    def test_rejects_invalid_notional(self):
        with self.assertRaises(ValueError):
            select_max_leverage("BTC-SWAP-USDT", "0", self.tiers)

    def test_rejects_overlapping_tiers(self):
        overlapping = [
            LeverageTier(Decimal("0"), Decimal("100"), 100),
            LeverageTier(Decimal("90"), None, 50),
        ]
        with self.assertRaises(ValueError):
            select_max_leverage("BTC-SWAP-USDT", "95", overlapping)

    def test_policy_caps_high_exchange_leverage_at_40(self):
        self.assertEqual(select_bot_leverage("BTC-SWAP-USDT", "2500", self.tiers), 40)
        self.assertEqual(select_bot_leverage("BTC-SWAP-USDT", "10000", self.tiers), 40)
        self.assertEqual(select_bot_leverage("BTC-SWAP-USDT", "25000", self.tiers), 20)

    def test_policy_keeps_10_as_minimum_when_exchange_allows_it(self):
        tiers = [LeverageTier(Decimal("0"), None, 10)]
        self.assertEqual(select_bot_leverage("ALT-SWAP-USDT", "100", tiers), 10)

    def test_policy_rejects_tier_below_10_instead_of_forcing_unsupported_leverage(self):
        tiers = [LeverageTier(Decimal("0"), None, 5)]
        with self.assertRaisesRegex(ValueError, "below the bot minimum of 10x"):
            select_bot_leverage("LOW-SWAP-USDT", "100", tiers)

if __name__ == "__main__":
    unittest.main()
