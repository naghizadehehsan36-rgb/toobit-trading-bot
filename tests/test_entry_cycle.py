import os
import unittest
import time
from decimal import Decimal
from unittest.mock import Mock, patch

from scripts.run_entry_cycle import count_open_positions, final_entry_side, run_cycle


class EntryCycleTests(unittest.TestCase):
    def test_final_strategy_side_is_reversed_and_random_test_can_remain_unchanged(self):
        self.assertEqual(final_entry_side("LONG"), "SHORT")
        self.assertEqual(final_entry_side("SHORT"), "LONG")
        self.assertEqual(final_entry_side("LONG", invert=False), "LONG")
        self.assertEqual(final_entry_side("SHORT", invert=False), "SHORT")
        with self.assertRaises(ValueError):
            final_entry_side("BUY")

    def test_open_position_count_includes_long_and_short_positions(selfself):
        self.assertEqual(count_open_positions([
            {"position": "0.01"}, {"position": "-0.02"}, {"position": "0"},
        ]), 2)

    @patch("scripts.run_entry_cycle.run_scan")
    @patch("scripts.run_entry_cycle.secrets.choice", side_effect=[{"symbol": "ETH-SWAP-USDT"}, "SHORT"])
    def test_one_shot_mode_randomizes_contract_and_direction_without_strategy_rules(self, choose, scan):
        scan.return_value = {
            "best_signal": None,
            "random_test_entry_candidates": [
                {"symbol": "BTC-SWAP-USDT"},
                {"symbol": "ETH-SWAP-USDT"},
            ],
        }
        api = Mock()
        with patch.dict(os.environ, {
            "TOOBIT_AUTO_ENTRY_ENABLED": "false",
            "TOOBIT_LIVE_TRADING_ENABLED": "false",
            "TOOBIT_ONE_SHOT_TEST_ENTRY": "true",
        }, clear=False):
            result = run_cycle(api)
        self.assertEqual(result["selected_signal"]["symbol"], "ETH-SWAP-USDT")
        self.assertEqual(result["selected_signal"]["side"], "SHORT")
        self.assertTrue(result["one_shot_test_entry_requested"])
        self.assertEqual(result["mode"], "PREVIEW_ONLY")
        self.assertEqual(result["entry_orders_sent"], 0)
        self.assertEqual(result["opportunity_report"]["confirmed_opportunity_count"], 0)
        scan.assert_called_once_with(api, random_test_mode=True)
        self.assertEqual(choose.call_count, 2)
        api.place_ioc_entry_and_protect.assert_not_called()
        api.configure_leverage_for_plan.assert_not_called()

    @patch("scripts.run_entry_cycle.run_scan")
    def test_signal_is_preview_only_when_gates_are_closed(self, scan):
        signal = {
            "symbol": "BTC-SWAP-USDT",
            "side": "LONG",
            "score": "91",
            "signal_candle_open_time": int(time.time() * 1000),
        }
        scan.return_value = {"best_signal": signal}
        api = Mock()
        with patch.dict(os.environ, {
            "TOOBIT_AUTO_ENTRY_ENABLED": "false",
            "TOOBIT_LIVE_TRADING_ENABLED": "false",
        }, clear=False):
            result = run_cycle(api)
        self.assertEqual(result["mode"], "PREVIEW_ONLY")
        self.assertEqual(result["entry_orders_sent"], 0)
        self.assertIn("disabled", result["reason"])
        opportunities = result["opportunity_report"]
        self.assertEqual(opportunities["confirmed_opportunity_count"], 1)
        self.assertEqual(opportunities["not_traded_opportunity_count"], 1)
        self.assertEqual(opportunities["not_traded_opportunities"][0]["symbol"], "BTC-SWAP-USDT")
        self.assertEqual(
            opportunities["not_traded_opportunities"][0]["reason_code"],
            "LIVE_ENTRY_GATES_DISABLED",
        )
        api.place_ioc_entry_and_protect.assert_not_called()
        api.configure_leverage_for_plan.assert_not_called()

    @patch("scripts.run_entry_cycle.run_scan")
    def test_full_position_cap_reports_every_confirmed_signal_as_rejected(self, scan):
        btc = {
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "score": "95",
            "signal_candle_open_time": int(time.time() * 1000),
        }
        eth = {
            "symbol": "ETH-SWAP-USDT", "side": "SHORT", "score": "87",
            "signal_candle_open_time": int(time.time() * 1000),
        }
        scan.return_value = {
            "best_signal": btc,
            "all_signal_candidates": [btc, eth],
        }
        api = Mock()
        api.api_key = "test-key"
        api.api_secret = "test-secret"
        api.get_daily_risk_snapshot.return_value = {
            "realized_pnl_usdt": Decimal("0"),
            "unrealized_pnl_usdt": Decimal("0"),
            "fees_usdt": Decimal("0"),
            "funding_paid_usdt": Decimal("0"),
        }
        api.get_futures_positions.return_value = [
            {"symbol": "BTC-SWAP-USDT", "position": "0.01"},
            {"symbol": "ETH-SWAP-USDT", "position": "-0.02"},
            {"symbol": "SOL-SWAP-USDT", "position": "0.03"},
            {"symbol": "XRP-SWAP-USDT", "position": "-0.04"},
            {"symbol": "DOGE-SWAP-USDT", "position": "0.05"},
        ]
        with patch.dict(os.environ, {
            "TOOBIT_AUTO_ENTRY_ENABLED": "true",
            "TOOBIT_LIVE_TRADING_ENABLED": "true",
            "TOOBIT_ONE_SHOT_TEST_ENTRY": "false",
        }, clear=False):
            result = run_cycle(api)

        self.assertEqual(result["mode"], "MAX_POSITION_CAP_REACHED")
        self.assertEqual(result["open_positions"], 5)
        audit = result["opportunity_report"]
        self.assertEqual(audit["confirmed_opportunity_count"], 2)
        self.assertEqual(audit["rejected_by_position_capacity_count"], 2)
        self.assertEqual(
            {item["symbol"] for item in audit["rejected_by_position_capacity"]},
            {"BTC-SWAP-USDT", "ETH-SWAP-USDT"},
        )
        self.assertTrue(all(
            item["reason_code"] == "MAX_OPEN_POSITIONS"
            for item in audit["rejected_by_position_capacity"]
        ))
        self.assertEqual(audit["not_traded_opportunity_count"], 0)
        api.get_contract.assert_not_called()
        api.place_ioc_entry_and_protect.assert_not_called()

    @patch("scripts.run_entry_cycle.run_scan")
    def test_daily_loss_lock_records_confirmed_signal_as_not_traded(self, scan):
        signal = {
            "symbol": "BTC-SWAP-USDT",
            "side": "LONG",
            "score": "91",
            "signal_candle_open_time": int(time.time() * 1000),
        }
        scan.return_value = {"best_signal": signal}
        api = Mock()
        api.get_daily_risk_snapshot.return_value = {
            "realized_pnl_usdt": Decimal("-12.10"),
            "unrealized_pnl_usdt": Decimal("0"),
            "fees_usdt": Decimal("0"),
            "funding_paid_usdt": Decimal("0"),
        }
        with patch.dict(os.environ, {
            "TOOBIT_AUTO_ENTRY_ENABLED": "true",
            "TOOBIT_LIVE_TRADING_ENABLED": "true",
        }, clear=False):
            result = run_cycle(api)
        self.assertEqual(result["mode"], "DAILY_RISK_LOCKED")
        self.assertEqual(result["daily_net_pnl_usdt"], "-12.10")
        self.assertEqual(result["entry_orders_sent"], 0)
        audit = result["opportunity_report"]
        self.assertEqual(audit["not_traded_opportunity_count"], 1)
        self.assertEqual(audit["not_traded_opportunities"][0]["reason_code"], "DAILY_LOSS_LIMIT")
        api.get_futures_positions.assert_not_called()
        api.place_ioc_entry_and_protect.assert_not_called()

    @patch("scripts.run_entry_cycle.run_scan")
    def test_no_signal_never_calls_execution(self, scan):
        scan.return_value = {"best_signal": None, "all_signal_candidates": []}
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
        self.assertEqual(result["opportunity_report"]["confirmed_opportunity_count"], 0)
        api.place_ioc_entry_and_protect.assert_not_called()

    @patch("scripts.run_entry_cycle.run_scan")
    def test_no_signal_reports_preview_when_live_gates_are_closed(self, scan):
        scan.return_value = {"best_signal": None, "all_signal_candidates": []}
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
