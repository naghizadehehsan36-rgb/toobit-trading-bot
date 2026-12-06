import unittest
from unittest.mock import Mock, patch

from toobit.client import ToobitAPIError
from toobit.scan import run_scan


class SupertrendBollingerScanTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.client.get_exchange_info.return_value = {"contracts": [
            {"symbol": "BTC-SWAP-USDT", "underlying": "BTC", "status": "TRADING",
             "inverse": False, "quoteAsset": "USDT"},
            {"symbol": "DOGE-SWAP-USDT", "underlying": "DOGE", "status": "TRADING",
             "inverse": False, "quoteAsset": "USDT"},
            {"symbol": "BAD-SWAP-USDT", "underlying": "BAD", "status": "TRADING",
             "inverse": False, "quoteAsset": "USDT"},
        ]}
        self.market_patcher = patch("toobit.scan.ToobitMarketData")
        self.market_cls = self.market_patcher.start()
        self.addCleanup(self.market_patcher.stop)
        self.market = self.market_cls.return_value
        self.market.server_time.return_value = 1_800_000_000_000
        self.market.klines.return_value = [["placeholder"]]
        self.clock_patcher = patch("toobit.scan._check_clock")
        self.clock_patcher.start()
        self.addCleanup(self.clock_patcher.stop)

    @patch("toobit.scan.analyze_daily_bars")
    @patch("toobit.scan.pair_12h_into_daily", return_value=[object()] * 40)
    def test_scans_only_backtested_universe_and_returns_long_candidates(self, _pair, analyze):
        session_end = self.market.server_time.return_value - 60_000
        def signal(symbol, bars):
            return {
                "symbol": symbol, "side": "LONG" if symbol.startswith("BTC") else None,
                "long_signal": symbol.startswith("BTC"),
                "signal_session_end_time": session_end,
                "signal_candle_open_time": session_end - 86_400_000,
            }
        analyze.side_effect = signal

        report = run_scan(self.client)

        self.assertEqual(report["mode"], "READ_ONLY")
        self.assertEqual(report["analyzed_contracts"], 2)
        self.assertEqual(report["active_long_count"], 1)
        self.assertEqual([x["symbol"] for x in report["all_signal_candidates"]], ["BTC-SWAP-USDT"])
        self.assertEqual(report["best_signal"]["symbol"], "BTC-SWAP-USDT")
        self.assertIn("BAD", report["missing_contracts"])
        self.assertEqual(self.market.klines.call_count, 2)
        for call in self.market.klines.call_args_list:
            self.assertEqual(call.kwargs["interval"], "12h")
            self.assertEqual(call.kwargs["limit"], 1000)

    @patch("toobit.scan.analyze_daily_bars")
    @patch("toobit.scan.pair_12h_into_daily", return_value=[object()] * 40)
    def test_incomplete_symbol_data_blocks_portfolio_scan(self, pair, analyze):
        analyze.side_effect = [
            {"symbol": "BTC-SWAP-USDT", "long_signal": True, "side": "LONG",
             "signal_session_end_time": 1_799_999_940_000},
            ValueError("missing daily session"),
        ]
        def analyze_or_raise(symbol, bars):
            result = analyze.side_effect.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        analyze.side_effect = analyze_or_raise
        with self.assertRaises(ToobitAPIError):
            run_scan(self.client)

    @patch("toobit.scan.analyze_daily_bars")
    @patch("toobit.scan.pair_12h_into_daily", return_value=[object()] * 40)
    def test_session_mismatch_blocks_portfolio_scan(self, _pair, analyze):
        analyze.side_effect = [
            {"symbol": "BTC-SWAP-USDT", "long_signal": True, "side": "LONG",
             "signal_session_end_time": 1_799_999_940_000},
            {"symbol": "DOGE-SWAP-USDT", "long_signal": False, "side": None,
             "signal_session_end_time": 1_799_913_540_000},
        ]
        with self.assertRaisesRegex(ToobitAPIError, "session mismatch"):
            run_scan(self.client)


if __name__ == "__main__":
    unittest.main()
