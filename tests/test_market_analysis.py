import unittest
from decimal import Decimal

from toobit.supertrend_bollinger import (
    DAY_MS, TWELVE_HOURS_MS, analyze_daily_bars, pair_12h_into_daily,
)


class DailyStrategyAnalysisTests(unittest.TestCase):
    def make_rows(self, days=60):
        start = (1_700_000_000_000 // DAY_MS) * DAY_MS + TWELVE_HOURS_MS
        rows = []
        previous = Decimal("100")
        for day in range(days):
            close = Decimal("100") + Decimal(day) * Decimal("0.8")
            for half in range(2):
                opened = start + day * DAY_MS + half * TWELVE_HOURS_MS
                current = close if half else (previous + close) / 2
                high, low = max(previous, current) * Decimal("1.01"), min(previous, current) * Decimal("0.99")
                rows.append([opened, str(previous), str(high), str(low), str(current),
                             "100", opened + TWELVE_HOURS_MS - 1, "1000"])
                previous = current
        return rows

    def test_daily_pairing_and_long_signal(self):
        rows = self.make_rows()
        bars = pair_12h_into_daily(rows, server_time_ms=rows[-1][0] + TWELVE_HOURS_MS)
        result = analyze_daily_bars("BTC-SWAP-USDT", bars)
        self.assertEqual(len(bars), 60)
        self.assertTrue(result["long_signal"])
        self.assertEqual(result["side"], "LONG")
        self.assertGreater(result["close"], result["bollinger_middle"])


if __name__ == "__main__":
    unittest.main()
