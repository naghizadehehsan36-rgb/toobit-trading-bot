import os
import unittest
from unittest.mock import Mock, patch

from scripts.run_entry_cycle import run_cycle


class EntryCycleTests(unittest.TestCase):
    @patch("scripts.run_entry_cycle.run_scan")
    def test_signal_is_preview_only_when_gates_are_closed(self, scan):
        scan.return_value = {
            "best_signal": {
                "symbol": "BTC-SWAP-USDT",
                "side": "LONG",
                "score": "91",
                "signal_candle_open_time": 1_700_000_000_000,
            }
        }
        api = Mock()
        with patch.dict(os.environ, {
            "TOOBIT_AUTO_ENTRY_ENABLED": "false",
            "TOOBIT_LIVE_TRADING_ENABLED": "false",
        }, clear=False):
            result = run_cycle(api)
        self.assertEqual(result["mode"], "PREVIEW_ONLY")
        self.assertEqual(result["entry_orders_sent"], 0)
        self.assertIn("disabled", result["reason"])
        api.place_ioc_entry_and_protect.assert_not_called()
        api.configure_leverage_for_plan.assert_not_called()

    @patch("scripts.run_entry_cycle.run_scan")
    def test_no_signal_never_calls_execution(self, scan):
        scan.return_value = {"best_signal": None}
        api = Mock()
        with patch.dict(os.environ, {
            "TOOBIT_AUTO_ENTRY_ENABLED": "true",
            "TOOBIT_LIVE_TRADING_ENABLED": "true",
        }, clear=False):
            result = run_cycle(api)
        self.assertEqual(result["mode"], "WAITING_FOR_SIGNAL")
        self.assertEqual(result["live_readiness"], "LIVE_READY")
        self.assertEqual(result["readiness_checks"], {
            "auto_entry_enabled": True,
            "live_trading_enabled": True,
            "api_credentials_available": True,
        })
        self.assertEqual(result["entry_orders_sent"], 0)
        api.place_ioc_entry_and_protect.assert_not_called()

    @patch("scripts.run_entry_cycle.run_scan")
    def test_no_signal_reports_preview_when_live_gates_are_closed(self, scan):
        scan.return_value = {"best_signal": None}
        api = Mock()
        with patch.dict(os.environ, {
            "TOOBIT_AUTO_ENTRY_ENABLED": "false",
            "TOOBIT_LIVE_TRADING_ENABLED": "true",
        }, clear=False):
            result = run_cycle(api)
        self.assertEqual(result["mode"], "WAITING_FOR_SIGNAL")
        self.assertEqual(result["live_readiness"], "PREVIEW_ONLY")
        self.assertFalse(result["readiness_checks"]["auto_entry_enabled"])
        self.assertEqual(result["entry_orders_sent"], 0)
        api.place_ioc_entry_and_protect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
