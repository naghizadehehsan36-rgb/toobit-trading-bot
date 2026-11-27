import unittest
from unittest.mock import Mock, patch

from toobit.scan import run_scan


class ReadOnlyScanTests(unittest.TestCase):
    @patch("toobit.scan._check_clock")
    @patch("toobit.scan.ToobitMarketData")
    def test_scan_reports_read_only_and_sends_no_orders(self, market_cls, _clock):
        client = Mock()
        client.get_exchange_info.return_value = {
            "contracts": [{
                "symbol": "BTC-SWAP-USDT",
                "status": "TRADING",
                "inverse": False,
                "quoteAsset": "USDT",
            }]
        }
        market = market_cls.return_value
        market.server_time.side_effect = [1_700_000_000_000, 1_700_000_000_100]
        market.contract_tickers_24h.return_value = [{
            "s": "BTC-SWAP-USDT", "t": 1_700_000_000_000,
            "qv": "2000000", "c": "100", "pcp": "1",
        }]
        market.contract_book_tickers.return_value = []
        market.funding_rates.return_value = []

        report = run_scan(client)

        self.assertEqual(report["mode"], "READ_ONLY")
        self.assertEqual(report["eligible_contracts"], 1)
        self.assertEqual(report["skipped_contracts"], 1)
        self.assertEqual(report["entry_orders_sent"], 0)
        self.assertIsNone(report["best_signal"])
        self.assertNotIn("place_order", str(client.method_calls))


if __name__ == "__main__":
    unittest.main()
