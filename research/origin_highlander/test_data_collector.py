"""Offline tests for Toobit collector pagination and data-quality guards."""
import unittest
from unittest.mock import patch

from research.origin_highlander import collect_toobit_data as collector


class CollectorTests(unittest.TestCase):
    def test_contract_map_filters_to_trading_usdt_perpetual_symbols(self):
        payload = {"contracts": [
            {"symbol": "BTC-SWAP-USDT", "baseAsset": "BTC", "quoteAsset": "USDT", "status": "TRADING"},
            {"symbol": "ETH-SWAP-USDT", "baseAsset": "ETH", "quoteAsset": "USDT", "status": "OFFLINE"},
            {"symbol": "BTC-SWAP-USDC", "baseAsset": "BTC", "quoteAsset": "USDC", "status": "TRADING"},
        ]}
        with patch.object(collector, "get_json", return_value=payload):
            result = collector.contract_map()
        self.assertEqual(list(result), ["BTC"])
        self.assertEqual(result["BTC"]["symbol"], "BTC-SWAP-USDT")

    def test_exchange_info_futures_base_asset_maps_to_underlying(self):
        # Actual Toobit futures metadata has baseAsset="BTC-SWAP-USDT"
        # and underlying="BTC"; requested universe uses the latter.
        payload = {"contracts": [
            {"symbol": "BTC-SWAP-USDT", "baseAsset": "BTC-SWAP-USDT",
             "quoteAsset": "USDT", "underlying": "BTC", "status": "TRADING"},
        ]}
        with patch.object(collector, "get_json", return_value=payload):
            result = collector.contract_map()
        self.assertIn("BTC", result)
        self.assertEqual(result["BTC"]["symbol"], "BTC-SWAP-USDT")

    def test_kline_pagination_advances_from_last_open_time(self):
        first = [[i * 60_000, "1", "2", "1", "2", "10", 0, "20", 2, "5", "10"] for i in range(1000)]
        second = [[60_000_000, "2", "3", "2", "3", "11", 0, "30", 3, "6", "18"]]
        with patch.object(collector, "get_json", side_effect=[first, second]) as mocked:
            rows = collector.fetch_klines("BTC-SWAP-USDT", "1m", 0, 60_060_000)
        self.assertEqual(len(rows), 1001)
        self.assertEqual(mocked.call_args_list[1].args[1]["startTime"], 60_000_000)

    def test_short_kline_page_does_not_stop_pagination(self):
        first = [[i * 60_000, "1", "2", "1", "2", "10", 0, "20", 2, "5", "10"] for i in range(999)]
        second = [[999 * 60_000, "2", "3", "2", "3", "11", 0, "30", 3, "6", "18"]]
        with patch.object(collector, "get_json", side_effect=[first, second]) as mocked:
            rows = collector.fetch_klines("BTC-SWAP-USDT", "1m", 0, 1000 * 60_000)
        self.assertEqual(len(rows), 1000)
        self.assertEqual(mocked.call_count, 2)
        self.assertEqual(mocked.call_args_list[1].args[1]["startTime"], 999 * 60_000)

    def test_short_mark_page_does_not_stop_pagination(self):
        first = [{"time": i * 60_000, "open": "1", "high": "2", "low": "1", "close": "2"} for i in range(1999)]
        second = [{"time": 1999 * 60_000, "open": "2", "high": "3", "low": "2", "close": "3"}]
        with patch.object(collector, "get_json", side_effect=[{"data": first}, {"data": second}]) as mocked:
            rows = collector.fetch_mark_klines("BTC-SWAP-USDT", "1m", 0, 2000 * 60_000)
        self.assertEqual(len(rows), 2000)
        self.assertEqual(mocked.call_count, 2)
        self.assertEqual(mocked.call_args_list[1].args[1]["from"], 1999 * 60_000)

    def test_quality_requires_full_requested_range(self):
        rows = [[0], [60_000], [120_000], [180_000]]
        complete = collector.quality(rows, 60_000, 0, 240_000)
        incomplete = collector.quality(rows[1:], 60_000, 0, 240_000)
        self.assertTrue(complete["range_covered"])
        self.assertEqual(complete["expected_bars"], 4)
        self.assertEqual(complete["coverage_ratio"], 1.0)
        self.assertFalse(incomplete["range_covered"])

    def test_open_candle_is_excluded_at_end_boundary(self):
        rows = [
            [0, "1", "2", "1", "2", "10", 0, "20", 2, "5", "10"],
            [60_000, "2", "3", "2", "3", "11", 0, "30", 3, "6", "18"],
        ]
        with patch.object(collector, "get_json", return_value=rows):
            result = collector.fetch_klines("BTC-SWAP-USDT", "1m", 0, 120_000)
        self.assertEqual([r[0] for r in result], [0, 60_000])

    def test_quality_reports_missing_bars(self):
        result = collector.quality([[0], [60_000], [180_000]], 60_000)
        self.assertEqual(result["gap_count"], 1)
        self.assertEqual(result["missing_bars_estimate"], 1)
        self.assertFalse(result["continuous"])

    def test_stalled_pagination_fails_closed(self):
        page = [[0, "1", "2", "1", "2", "10", 0, "20", 2, "5", "10"]]
        with patch.object(collector, "get_json", return_value=page):
            with self.assertRaises(collector.ApiError):
                collector.fetch_klines("BTC-SWAP-USDT", "1m", 60_000, 180_000)


if __name__ == "__main__":
    unittest.main()
