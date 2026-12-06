import unittest
from unittest.mock import Mock, patch

from toobit.position_manager import PositionManagementError, manage_position_once


class StrategyPositionManagerTests(unittest.TestCase):
    @patch("toobit.position_manager.run_portfolio_cycle")
    def test_manager_runs_signal_exit_reconciliation_only(self, run):
        run.return_value = {
            "mode": "STRATEGY_EXIT_RECONCILIATION",
            "closed_positions": [{"symbol": "BTC-SWAP-USDT"}],
        }
        client = Mock()
        result = manage_position_once(client)
        self.assertEqual(result["mode"], "STRATEGY_EXIT_RECONCILIATION")
        run.assert_called_once_with(client, allow_entries=False, allow_exits=True)

    @patch("toobit.position_manager.run_portfolio_cycle", side_effect=RuntimeError("bad market data"))
    def test_manager_wraps_failed_strategy_reconciliation(self, run):
        with self.assertRaisesRegex(PositionManagementError, "bad market data"):
            manage_position_once(Mock())


if __name__ == "__main__":
    unittest.main()
