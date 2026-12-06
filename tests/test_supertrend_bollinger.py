import unittest
from decimal import Decimal

from toobit.supertrend_bollinger import (
    DAY_MS, TWELVE_HOURS_MS, analyze_daily_bars, pair_12h_into_daily,
)


class SupertrendBollingerTests(unittest.TestCase):
    def make_rows(self, days=60, *, rising=True):
        start = 1_700_000_000_000
        start = (start // DAY_MS) * DAY_MS + TWELVE_HOURS_MS
        rows = []
        previous = Decimal("100")
        for day in range(days):
            close = Decimal("100") + Decimal(day) * (Decimal("0.8") if rising else Decimal("-0.8"))
            if close <= 2:
                close = Decimal("2")
            for half in range(2):
                opened = start + day * DAY_MS + half * TWELVE_HOURS_MS
                op = previous
                cl = close if half == 1 else (previous + close) / 2
                hi = max(op, cl) * Decimal("1.01")
                lo = min(op, cl) * Decimal("0.99")
                rows.append([
                    opened, str(op), str(hi), str(lo), str(cl),
                    "100", opened + TWELVE_HOURS_MS - 1, "1000000",
                ])
                previous = cl
        return rows

    def test_pairs_12h_into_noon_to_noon_daily_bars(self):
        rows = self.make_rows(60)
        now = rows[-1][0] + TWELVE_HOURS_MS
        bars = pair_12h_into_daily(rows, server_time_ms=now)
        self.assertEqual(len(bars), 60)
        self.assertEqual(bars[0].open_time % DAY_MS, TWELVE_HOURS_MS)
        self.assertEqual(bars[-1].end_time, now)
        self.assertEqual(bars[-1].quote_volume, Decimal("2000000"))

    def test_ignores_unclosed_12h_candle_and_incomplete_day(self):
        rows = self.make_rows(60)
        rows = rows[:-1]
        now = rows[-1][0] + TWELVE_HOURS_MS - 1
        bars = pair_12h_into_daily(rows, server_time_ms=now)
        self.assertEqual(len(bars), 59)

    def test_rejects_gapped_daily_history(self):
        rows = self.make_rows(60)
        del rows[40:42]
        now = rows[-1][0] + TWELVE_HOURS_MS
        with self.assertRaisesRegex(ValueError, "missing or irregular"):
            pair_12h_into_daily(rows, server_time_ms=now)

    def test_long_signal_matches_supertrend_bollinger_and_volatility_rules(self):
        rows = self.make_rows(60, rising=True)
        now = rows[-1][0] + TWELVE_HOURS_MS
        bars = pair_12h_into_daily(rows, server_time_ms=now)
        signal = analyze_daily_bars("BTC-SWAP-USDT", bars)
        self.assertTrue(signal["long_signal"])
        self.assertEqual(signal["side"], "LONG")
        self.assertEqual(signal["supertrend_direction"], 1)
        self.assertGreater(signal["close"], signal["bollinger_middle"])
        self.assertGreater(signal["true_range_sma_ratio"], Decimal("0.85"))

    def test_downtrend_does_not_create_long_signal(self):
        rows = self.make_rows(60, rising=False)
        now = rows[-1][0] + TWELVE_HOURS_MS
        bars = pair_12h_into_daily(rows, server_time_ms=now)
        signal = analyze_daily_bars("BTC-SWAP-USDT", bars)
        self.assertFalse(signal["long_signal"])
        self.assertIsNone(signal["side"])


if __name__ == "__main__":
    unittest.main()
