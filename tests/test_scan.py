import unittest
from decimal import Decimal
from unittest.mock import Mock, patch

from toobit.scan import run_scan, _trade_flow_imbalance, _oi_change_score


class ReadOnlyScanTests(unittest.TestCase):
    def test_taker_flow_uses_aggressive_side_and_quote_notional(self):
        imbalance, buy, sell = _trade_flow_imbalance([
            {"p": "10", "q": "2", "ibm": False},
            {"p": "5", "q": "2", "ibm": True},
        ])
        self.assertEqual(buy, Decimal("20"))
        self.assertEqual(sell, Decimal("10"))
        self.assertEqual(imbalance, Decimal("1") / Decimal("3"))

    def test_open_interest_momentum_score_uses_available_windows(self):
        self.assertEqual(_oi_change_score(Decimal("1"), Decimal("-2")), Decimal("0"))
        self.assertEqual(_oi_change_score(None, Decimal("2")), Decimal("1"))
        self.assertIsNone(_oi_change_score(None, None))

    @patch("toobit.scan._check_clock")
    @patch("toobit.scan.ToobitMarketData")
    def test_random_test_selection_still_enforces_minimum_turnover(self, market_cls, _clock):
        client = Mock()
        client.get_exchange_info.return_value = {"contracts": [
            {"symbol": "LIQUID-SWAP-USDT", "status": "TRADING", "inverse": False, "quoteAsset": "USDT"},
            {"symbol": "THIN-SWAP-USDT", "status": "TRADING", "inverse": False, "quoteAsset": "USDT"},
        ]}
        market = market_cls.return_value
        market.server_time.side_effect = [1_700_000_000_000, 1_700_000_000_100]
        market.contract_tickers_24h.return_value = [
            {"s": "LIQUID-SWAP-USDT", "qv": "1000000"},
            {"s": "THIN-SWAP-USDT", "qv": "999999.99"},
        ]

        report = run_scan(client, random_test_mode=True)

        self.assertEqual(report["eligible_contracts"], 1)
        self.assertEqual(
            [row["symbol"] for row in report["random_test_entry_candidates"]],
            ["LIQUID-SWAP-USDT"],
        )
        market.depth.assert_not_called()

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
