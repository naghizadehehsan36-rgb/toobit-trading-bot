import unittest
from collections import Counter
from decimal import Decimal

from toobit.market_analysis import Candle, analyze_symbol, parse_candles


class MarketAnalysisTests(unittest.TestCase):
    def make_rows(self, count=660):
        start = (1_700_000_000_000 // 300_000) * 300_000
        return [
            [start + i * 300_000, "100", "100.1", "99.9", "100", "10", 0, "1000"]
            for i in range(count)
        ]

    def test_parser_keeps_only_fully_closed_candles(self):
        rows = self.make_rows(3)
        now = rows[-1][0] + 300_000 - 1
        parsed = parse_candles(rows, server_time_ms=now)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[-1].open_time, rows[-2][0])

    def test_parser_rejects_duplicate_and_irregular_candles(self):
        rows = self.make_rows(3)
        with self.assertRaises(ValueError):
            parse_candles([rows[0], rows[0]], server_time_ms=rows[-1][0] + 900_000)
        broken = [rows[0], rows[2]]
        with self.assertRaises(ValueError):
            parse_candles(broken, server_time_ms=rows[-1][0] + 900_000)

    def test_parser_rejects_invalid_prices(self):
        rows = self.make_rows(2)
        rows[0][2] = "99"
        with self.assertRaises(ValueError):
            parse_candles(rows, server_time_ms=rows[-1][0] + 600_000)

    def test_flat_market_produces_no_signal(self):
        rows = self.make_rows()
        server_time = rows[-1][0] + 300_000
        candles = parse_candles(rows, server_time_ms=server_time)
        diagnostics = {"symbol_filter_rejections": Counter(), "direction_filter_rejections": Counter()}
        result = analyze_symbol(
            symbol="TEST-SWAP-USDT",
            candles=candles,
            server_time_ms=server_time,
            volume_24h_usdt="2000000",
            best_bid="99.99",
            best_ask="100.01",
            book_time_ms=server_time,
            funding_rate="0",
            funding_period="8H",
            diagnostics=diagnostics,
        )
        self.assertEqual(result, [])
        self.assertEqual(diagnostics["direction_filter_rejections"]["LONG:no_12_candle_breakout"], 1)
        self.assertEqual(diagnostics["direction_filter_rejections"]["SHORT:no_12_candle_breakout"], 1)

    def test_stale_order_book_is_rejected(self):
        rows = self.make_rows()
        server_time = rows[-1][0] + 300_000
        candles = parse_candles(rows, server_time_ms=server_time)
        with self.assertRaises(ValueError):
            analyze_symbol(
                symbol="TEST-SWAP-USDT",
                candles=candles,
                server_time_ms=server_time,
                volume_24h_usdt="2000000",
                best_bid="99.99",
                best_ask="100.01",
                book_time_ms=server_time - 2_001,
            )


if __name__ == "__main__":
    unittest.main()
