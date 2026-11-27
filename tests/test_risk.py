import unittest
from decimal import Decimal

from toobit.risk import stop_price_from_entry, stop_roi_for_peak


class StopPolicyTests(unittest.TestCase):
    def test_stop_roi_steps(self):
        cases = [
            ("0", "-32"),
            ("63.99", "-32"),
            ("64", "0"),
            ("127.99", "0"),
            ("128", "64"),
            ("192", "128"),
            ("256", "192"),
            ("320", "256"),
        ]
        for peak, expected in cases:
            with self.subTest(peak=peak):
                self.assertEqual(stop_roi_for_peak(peak), Decimal(expected))

    def test_long_and_short_stop_prices(self):
        self.assertEqual(stop_price_from_entry("100", 10, "long", -32), Decimal("99.68"))
        self.assertEqual(stop_price_from_entry("100", 10, "short", -32), Decimal("100.32"))
        self.assertEqual(stop_price_from_entry("100", 10, "long", 64), Decimal("100.64"))
        self.assertEqual(stop_price_from_entry("100", 10, "short", 64), Decimal("99.36"))

    def test_rejects_invalid_inputs(self):
        for args in [
            ("0", 10, "long", -32),
            ("100", 0, "long", -32),
            ("100", 10, "buy", -32),
            ("100", 10, "long", -1000),
        ]:
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    stop_price_from_entry(*args)


if __name__ == "__main__":
    unittest.main()
