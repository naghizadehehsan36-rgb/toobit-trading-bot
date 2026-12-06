import json
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from toobit.portfolio import (
    _account_metrics, _gross_exposure, _quantity_for_notional,
    run_portfolio_cycle,
)


class SupertrendPortfolioCycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = str(Path(self.tmp.name) / "strategy_state.json")
        self.signal = {
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "long_signal": True,
            "signal_session_end_time": 1_800_000_000_000,
            "signal_candle_open_time": 1_799_913_600_000,
        }
        self.scan = {
            "strategy": "Supertrend + Bollinger exact Toobit backtest",
            "daily_session_end_ms": 1_800_000_000_000,
            "analyzed_contracts": 1,
            "all_symbol_signals": [self.signal],
            "all_signal_candidates": [self.signal],
            "strategy_rules": {"portfolio": "max 20% each, gross <=1x"},
        }

    @patch("toobit.portfolio.run_scan")
    def test_preview_mode_never_reads_or_mutates_account(self, scan):
        scan.return_value = self.scan
        client = Mock()
        with patch.dict(os.environ, {
            "TOOBIT_LIVE_TRADING_ENABLED": "false",
            "TOOBIT_AUTO_ENTRY_ENABLED": "true",
            "TOOBIT_STRATEGY_STATE_PATH": self.state_path,
        }, clear=False):
            result = run_portfolio_cycle(client)
        self.assertEqual(result["mode"], "PREVIEW_ONLY")
        self.assertEqual(result["entry_orders_sent"], 0)
        client.get_futures_positions.assert_not_called()
        client.place_ioc_limit_order.assert_not_called()

    @patch("toobit.portfolio.run_scan")
    def test_already_processed_daily_session_does_not_duplicate_entries(self, scan):
        scan.return_value = self.scan
        Path(self.state_path).write_text(json.dumps({
            "version": 1,
            "last_processed_session_ms": self.scan["daily_session_end_ms"],
            "positions": {},
        }))
        client = Mock()
        client.get_futures_positions.return_value = []
        with patch.dict(os.environ, {
            "TOOBIT_LIVE_TRADING_ENABLED": "true",
            "TOOBIT_AUTO_ENTRY_ENABLED": "true",
            "TOOBIT_STRATEGY_STATE_PATH": self.state_path,
        }, clear=False):
            result = run_portfolio_cycle(client)
        self.assertEqual(result["mode"], "NO_NEW_DAILY_SESSION")
        client.place_ioc_limit_order.assert_not_called()
        client.set_position_stop_loss.assert_not_called()
        client.set_position_take_profit.assert_not_called()

    def test_account_metrics_use_equity_and_available_balance(self):
        client = Mock()
        positions = [{"position": "1", "margin": "10", "unrealizedPnL": "2"}]
        client.get_futures_balance.return_value = [{
            "coin": "USDT", "equity": "1000", "availableBalance": "700",
        }]
        equity, available = _account_metrics(client, positions)
        self.assertEqual(equity, Decimal("1000"))
        self.assertEqual(available, Decimal("700"))

    def test_gross_exposure_counts_all_account_positions(self):
        client = Mock()
        client.get_contract.return_value = {"contractMultiplier": "1"}
        client.get_mark_price.return_value = Decimal("100")
        positions = [
            {"symbol": "BTC-SWAP-USDT", "position": "1", "positionValue": "100"},
            {"symbol": "ETH-SWAP-USDT", "position": "2", "positionValue": "200"},
        ]
        self.assertEqual(_gross_exposure(client, positions), Decimal("300"))

    def test_quantity_is_rounded_down_to_exchange_step(self):
        client = Mock()
        client.get_contract.return_value = {
            "contractMultiplier": "1",
            "minTradePrecision": "0.1",
            "filters": [{"filterType": "LOT_SIZE", "minQty": "0.1", "stepSize": "0.1"}],
        }
        self.assertEqual(
            _quantity_for_notional(client, "BTC-SWAP-USDT", Decimal("109.9"), Decimal("10")),
            Decimal("10.9"),
        )


if __name__ == "__main__":
    unittest.main()
