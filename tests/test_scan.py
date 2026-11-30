import unittest
from unittest.mock import Mock, patch

from toobit.scan import run_scan


class ReadOnlyScanTests(unittest.TestCase):
    @patch("toobit.scan._check_clock")
    @patch("toobit.scan.ToobitMarketData")
    def test_scan_reports_read_only_and_sends_no_orders(self, market_cls, _clock):
        client = Mock()
        client.get_exchange_info.return_value = {"contracts": []}
        market = market_cls.return_value
        market.server_time.side_effect = [1_700_000_000_000, 1_700_000_000_100]
        market.contract_tickers_24h.return_value = []

        report = run_scan(client)

        self.assertEqual(report["mode"], "READ_ONLY")
        self.assertEqual(report["eligible_contracts"], 0)
        self.assertEqual(report["failed_contracts"], 0)
        self.assertEqual(report["entry_orders_sent"], 0)
        self.assertIsNone(report["best_signal"])
        self.assertEqual(report["all_signal_candidates"], [])
        self.assertEqual(report["all_signal_candidate_count"], 0)
        self.assertEqual(len(report["strategy_diagnostics"]["selection_rules"]), 2)
        self.assertNotIn("place_order", str(client.method_calls))
        market.funding_rates.assert_not_called()
        market.open_interest.assert_not_called()


if __name__ == "__main__":
    unittest.main()
