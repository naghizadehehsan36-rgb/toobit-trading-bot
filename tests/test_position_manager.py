import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

from toobit.position_manager import PositionManagementError, manage_position_once


class PositionManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.position_path = Path(self.tmp.name) / "position.json"
        self.daily_path = Path(self.tmp.name) / "daily.json"
        self.client = Mock()
        self.client.get_daily_risk_snapshot.return_value = {
            "realized_pnl_usdt": Decimal("0"),
            "unrealized_pnl_usdt": Decimal("0"),
            "fees_usdt": Decimal("0"),
            "funding_paid_usdt": Decimal("0"),
        }
        self.position = {
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "1",
            "avgPrice": "100", "leverage": "10", "positionValue": "100", "margin": "10",
            "unrealizedPnL": "7", "marginType": "ISOLATED",
        }
        self.client.get_futures_positions.return_value = [self.position]
        self.client.close_position_with_ioc_and_preserve_stop.return_value = {"closed": True}
        self.client.get_contract.return_value = {
            "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.1"}]
        }
        self.client.get_mark_price.side_effect = lambda symbol: Decimal("110") if symbol == "BTC-SWAP-USDT" else Decimal("113")
        self.client.set_position_stop_loss.return_value = {"verified": True}
        self.client.get_open_algo_orders.side_effect = lambda symbol, stop_category: [{
            "symbol": symbol, "positionSide": "LONG",
            "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP",
            "status": "ORDER_NEW", "triggerBy": "MARK_PRICE", "stopPrice": "96.8",
        }]

    def _seed_state(self, symbol="BTC-SWAP-USDT", side="LONG", entry="100"):
        from toobit.position_state import create_position_state, save_position_state
        state = create_position_state(
            symbol=symbol, side=side, quantity_contracts="1",
            entry_price=entry, opened_at_ms=1700000000000,
        )
        save_position_state(self.position_path, state)

    def test_trailing_stop_advances_at_64_point_roi_milestone(self):
        self._seed_state()
        result = manage_position_once(
            self.client, position_state_path=self.position_path,
            daily_state_path=self.daily_path, timestamp_ms=1800000000000,
        )
        self.assertTrue(result["stop_advanced"])
        self.assertEqual(result["current_roi_percent"], Decimal("70"))
        self.assertEqual(result["stop_roi_percent"], Decimal("0"))
        self.client.set_position_stop_loss.assert_called_once_with(
            "BTC-SWAP-USDT", "LONG", Decimal("100.0"), trigger_by="MARK_PRICE"
        )

    def test_untracked_position_is_reported_and_left_untouched(self):
        result = manage_position_once(
            self.client, position_state_path=self.position_path,
            daily_state_path=self.daily_path, timestamp_ms=1800000000000,
        )
        self.assertTrue(result["position_open"])
        self.assertEqual(result["open_position_count"], 1)
        self.assertEqual(result["managed_position_count"], 0)
        self.assertEqual(result["unmanaged_position_count"], 1)
        self.assertEqual(result["unmanaged_positions"][0]["symbol"], "BTC-SWAP-USDT")
        self.client.get_open_algo_orders.assert_not_called()
        self.client.set_position_stop_loss.assert_not_called()

    def test_untracked_position_does_not_block_tracked_position_trailing(self):
        self._seed_state(symbol="EUL-SWAP-USDT")
        untracked = dict(self.position, symbol="BTC-SWAP-USDT", unrealizedPnL="0")
        tracked = dict(self.position, symbol="EUL-SWAP-USDT", unrealizedPnL="7")
        self.client.get_futures_positions.return_value = [untracked, tracked]

        result = manage_position_once(
            self.client, position_state_path=self.position_path,
            daily_state_path=self.daily_path, timestamp_ms=1800000000000,
        )

        self.assertTrue(result["position_open"])
        self.assertEqual(result["open_position_count"], 2)
        self.assertEqual(result["managed_position_count"], 1)
        self.assertEqual(result["unmanaged_position_count"], 1)
        self.assertEqual(result["unmanaged_positions"][0]["symbol"], "BTC-SWAP-USDT")
        self.assertEqual(result["managed_positions"][0]["symbol"], "EUL-SWAP-USDT")
        self.client.set_position_stop_loss.assert_called_once_with(
            "EUL-SWAP-USDT", "LONG", Decimal("100.0"), trigger_by="MARK_PRICE"
        )

    def test_historical_peak_does_not_advance_stop_when_current_roi_is_below_64(self):
        from toobit.position_state import create_position_state, save_position_state
        state = create_position_state(
            symbol="BTC-SWAP-USDT", side="LONG", quantity_contracts="1",
            entry_price="100", opened_at_ms=1700000000000,
            initial_peak_roi_percent="200",
        )
        save_position_state(self.position_path, state)
        self.position["unrealizedPnL"] = "5"
        result = manage_position_once(
            self.client, position_state_path=self.position_path,
            daily_state_path=self.daily_path, timestamp_ms=1800000000000,
        )
        self.assertFalse(result["stop_advanced"])
        self.assertEqual(result["stop_roi_percent"], Decimal("-32"))
        self.client.set_position_stop_loss.assert_not_called()

    def test_daily_limit_blocks_entries_but_keeps_managing_open_position(self):
        self._seed_state()
        self.client.get_daily_risk_snapshot.return_value = {
            "realized_pnl_usdt": Decimal("-6.0"),
            "unrealized_pnl_usdt": Decimal("0"),
            "fees_usdt": Decimal("0"),
            "funding_paid_usdt": Decimal("0"),
        }
        self.position["unrealizedPnL"] = "0"
        result = manage_position_once(
            self.client, position_state_path=self.position_path,
            daily_state_path=self.daily_path, timestamp_ms=1800000000000,
        )
        self.assertTrue(result["daily_loss_limit_hit"])
        self.assertFalse(result["new_entries_allowed"])
        self.assertTrue(result["position_open"])
        self.assertFalse(result["controlled_close_required"])
        self.client.close_position_with_ioc_and_preserve_stop.assert_not_called()
        self.client.flash_close_position.assert_not_called()

    def test_five_positions_are_managed_with_independent_state_and_stops(self):
        symbols = [
            "BTC-SWAP-USDT", "ETH-SWAP-USDT", "SOL-SWAP-USDT",
            "XRP-SWAP-USDT", "DOGE-SWAP-USDT",
        ]
        positions = []
        for index, symbol in enumerate(symbols):
            self._seed_state(symbol, entry="100")
            positions.append(dict(
                self.position, symbol=symbol, unrealizedPnL=str(7 + index),
            ))
        self.client.get_futures_positions.return_value = positions
        result = manage_position_once(
            self.client, position_state_path=self.position_path,
            daily_state_path=self.daily_path, timestamp_ms=1800000000000,
        )
        self.assertEqual(result["open_position_count"], 5)
        self.assertEqual(
            {item["symbol"] for item in result["managed_positions"]},
            set(symbols),
        )
        self.assertEqual(self.client.set_position_stop_loss.call_count, 5)
        from toobit.position_state import load_position_states
        states = load_position_states(self.position_path)
        self.assertEqual(len(states), 5)

    def test_more_than_five_open_positions_fail_closed(self):
        self._seed_state()
        symbols = [
            "ETH-SWAP-USDT", "SOL-SWAP-USDT", "XRP-SWAP-USDT",
            "DOGE-SWAP-USDT", "BNB-SWAP-USDT",
        ]
        others = [dict(self.position, symbol=symbol) for symbol in symbols]
        self.client.get_futures_positions.return_value = [self.position, *others]
        with self.assertRaises(PositionManagementError):
            manage_position_once(
                self.client, position_state_path=self.position_path,
                daily_state_path=self.daily_path, timestamp_ms=1800000000000,
            )
        self.client.set_position_stop_loss.assert_not_called()


if __name__ == "__main__":
    unittest.main()
