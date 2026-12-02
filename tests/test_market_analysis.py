import unittest
from decimal import Decimal

from toobit.market_analysis import analyze_symbol, parse_candles


class MarketAnalysisTests(unittest.TestCase):
    def make_rows(self, count=12, closes=None):
        start = (1_700_000_000_000 // 300_000) * 300_000
        closes = closes or ["100"] * count
        rows = []
        for i, close in enumerate(closes):
            price = Decimal(close)
            rows.append([start + i * 300_000, str(price), str(price * Decimal("1.001")),
                         str(price * Decimal("0.999")), str(price), "10", 0, "1000"])
        return rows

    def test_parser_keeps_only_fully_closed_candles(self):
        rows = self.make_rows(3)
        parsed = parse_candles(rows, server_time_ms=rows[-1][0] + 300_000 - 1)
        self.assertEqual(len(parsed), 2)

    def test_parser_rejects_duplicate_and_irregular_candles(self):
        rows = self.make_rows(3)
        with self.assertRaises(ValueError):
            parse_candles([rows[0], rows[0]], server_time_ms=rows[-1][0] + 900_000)
        with self.assertRaises(ValueError):
            parse_candles([rows[0], rows[2]], server_time_ms=rows[-1][0] + 900_000)

    def test_parser_rejects_invalid_prices(self):
        rows = self.make_rows(2)
        rows[0][2] = "99"
        with self.assertRaises(ValueError):
            parse_candles(rows, server_time_ms=rows[-1][0] + 600_000)

    def analyze(self, closes, turnover="2000000"):
        rows = self.make_rows(len(closes), closes)
        now = rows[-1][0] + 300_000
        candles = parse_candles(rows, server_time_ms=now)
        return analyze_symbol(
            symbol="TEST-SWAP-USDT", candles=candles, server_time_ms=now,
            volume_24h_usdt=turnover, best_bid=str(Decimal(closes[-1]) * Decimal("0.9999")),
            best_ask=str(Decimal(closes[-1]) * Decimal("1.0001")), book_time_ms=now,
        )

    def test_more_than_4_percent_rise_selects_long(self):
        closes = ["100"] * 6 + ["105"] + ["105"] * 5
        result = self.analyze(closes)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["side"], "LONG")
        self.assertGreater(result[0]["price_move_30m_pct"], Decimal("4"))

    def test_more_than_4_percent_drop_selects_short(self):
        closes = ["100"] * 6 + ["95"] + ["95"] * 5
        result = self.analyze(closes)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["side"], "SHORT")
        self.assertLess(result[0]["price_move_30m_pct"], Decimal("-4"))

    def test_exactly_4_percent_does_not_qualify(self):
        closes = ["100"] * 6 + ["104"] + ["104"] * 5
        self.assertEqual(self.analyze(closes), [])

    def test_move_below_4_percent_does_not_qualify(self):
        closes = ["100"] * 6 + ["103.99"] + ["103.99"] * 5
        self.assertEqual(self.analyze(closes), [])

    def test_24h_turnover_of_exactly_one_million_qualifies(self):
        closes = ["100"] * 6 + ["105"] + ["105"] * 5
        self.assertEqual(len(self.analyze(closes, "1000000")), 1)

    def test_24h_turnover_below_one_million_is_rejected(self):
        closes = ["100"] * 6 + ["105"] + ["105"] * 5
        self.assertEqual(self.analyze(closes, "999999.99"), [])

    def test_stale_order_book_is_rejected(self):
        rows = self.make_rows()
        now = rows[-1][0] + 300_000
        candles = parse_candles(rows, server_time_ms=now)
        with self.assertRaises(ValueError):
            analyze_symbol(
                symbol="TEST-SWAP-USDT", candles=candles, server_time_ms=now,
                volume_24h_usdt="2000000", best_bid="99.99", best_ask="100.01",
                book_time_ms=now - 2_001,
            )


if __name__ == "__main__":
    unittest.main()
