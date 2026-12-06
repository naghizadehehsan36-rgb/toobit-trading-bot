import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

from toobit.position_manager import PositionManagementError, manage_position_once
from toobit.position_state import create_position_state, save_position_state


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
        self.client.get_contract.return_value = {
            "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.1"}]
        }
        self.client.get_open_algo_orders.return_value = []
        self.client.set_position_stop_loss.return_value = {
            "verified": True, "verifiedOrder": {"stopPrice": "96.8"}
        }
        self.client.set_position_take_profit.return_value = {"verified": True}

    def _seed_state(self, symbol="BTC-SWAP-USDT", side="LONG", entry="100"):
        state = create_position_state(
            symbol=symbol, side=side, quantity_contracts="1",
            entry_price=entry, opened_at_ms=1700000000000,
            target_roi_percent="100", stop_loss_enabled=True,
        )
        save_position_state(self.position_path, state)

    def test_missing_exit_pair_is_set_at_minus32_sl_and_plus100_tp(self):
        self._seed_state()
        result = manage_position_once(
            self.client, position_state_path=self.position_path,
            daily_state_path=self.daily_path, timestamp_ms=1800000000000,
        )
        managed = result["managed_positions"][0]
        self.assertTrue(managed["take_profit_verified"])
        self.assertEqual(managed["take_profit_roi_percent"], Decimal("100"))
        self.assertEqual(managed["take_profit_price"], Decimal("110.0"))
        self.assertEqual(managed["stop_loss_roi_percent"], Decimal("-32"))
        self.assertEqual(managed["stop_loss_price"], Decimal("96.8"))
        self.assertTrue(managed["stop_loss_active"])
        self.client.set_position_stop_loss.assert_called_once_with(
            "BTC-SWAP-USDT", "LONG", Decimal("96.8"), trigger_by="MARK_PRICE"
        )
        self.client.set_position_take_profit.assert_called_once_with(
            "BTC-SWAP-USDT", "LONG", Decimal("110.0"), trigger_by="MARK_PRICE"
        )
        self.assertTrue(result["stop_loss_enabled"])

    def test_existing_correct_exit_pair_is_reused(self):
        self._seed_state()
        self.client.get_open_algo_orders.return_value = [
            {
                "symbol": "BTC-SWAP-USDT", "positionSide": "LONG",
                "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP",
                "status": "ORDER_NEW", "triggerBy": "MARK_PRICE",
                "stopPrice": "96.8", "origQty": "0",
            },
            {
                "symbol": "BTC-SWAP-USDT", "positionSide": "LONG",
                "stopOrderType": "TAKE_PROFIT", "stopType": "FIXED_STOP",
                "status": "ORDER_NEW", "triggerBy": "MARK_PRICE",
                "stopPrice": "110.0", "origQty": "0",
            },
        ]
        result = manage_position_once(
            self.client, position_state_path=self.position_path,
            daily_state_path=self.daily_path, timestamp_ms=1800000000000,
        )
        self.client.set_position_stop_loss.assert_not_called()
        self.client.set_position_take_profit.assert_not_called()
        self.assertTrue(result["managed_positions"][0]["stop_loss_active"])

    def test_existing_take_profit_at_different_price_is_preserved(self):
        self._seed_state()
        self.client.get_open_algo_orders.return_value = [
            {
                "symbol": "BTC-SWAP-USDT", "positionSide": "LONG",
                "stopOrderType": "STOP_LOSS", "stopType": "FIXED_STOP",
                "status": "ORDER_NEW", "triggerBy": "MARK_PRICE",
                "stopPrice": "96.8", "origQty": "0",
            },
            {
                "symbol": "BTC-SWAP-USDT", "positionSide": "LONG",
                "stopOrderType": "TAKE_PROFIT", "stopType": "FIXED_STOP",
                "status": "ORDER_NEW", "triggerBy": "MARK_PRICE",
                "stopPrice": "108.0", "origQty": "1",
            },
        ]
        result = manage_position_once(
            self.client, position_state_path=self.position_path,
            daily_state_path=self.daily_path, timestamp_ms=1800000000000,
        )
        managed = result["managed_positions"][0]
        self.assertEqual(managed["take_profit_price"], Decimal("108.0"))
        self.assertEqual(managed["take_profit_roi_percent"], Decimal("80.0"))
        self.assertTrue(managed["take_profit_verified"])
        self.assertFalse(managed["exits_updated"])
        self.client.set_position_stop_loss.assert_not_called()
        self.client.set_position_take_profit.assert_not_called()

    def test_partial_existing_take_profit_fails_closed_without_replacement(self):
        self._seed_state()
        self.client.get_open_algo_orders.return_value = [{
            "symbol": "BTC-SWAP-USDT", "positionSide": "LONG",
            "stopOrderType": "TAKE_PROFIT", "stopType": "FIXED_STOP",
            "status": "ORDER_NEW", "triggerBy": "MARK_PRICE",
            "stopPrice": "108.0", "origQty": "0.5",
        }]
        with self.assertRaisesRegex(PositionManagementError, "does not cover the full open quantity"):
            manage_position_once(
                self.client, position_state_path=self.position_path,
                daily_state_path=self.daily_path, timestamp_ms=1800000000000,
            )
        self.client.set_position_take_profit.assert_not_called()

    def test_untracked_position_is_reported_and_left_untouched(self):
        result = manage_position_once(
            self.client, position_state_path=self.position_path,
            daily_state_path=self.daily_path, timestamp_ms=1800000000000,
        )
        self.assertEqual(result["unmanaged_position_count"], 1)
        self.client.get_open_algo_orders.assert_not_called()
        self.client.set_position_stop_loss.assert_not_called()
        self.client.set_position_take_profit.assert_not_called()

    def test_daily_loss_limit_blocks_entries_but_keeps_tp_management(self):
        self._seed_state()
        self.client.get_daily_risk_snapshot.return_value = {
            "realized_pnl_usdt": Decimal("-12"),
            "unrealized_pnl_usdt": Decimal("0"),
            "fees_usdt": Decimal("0"),
            "funding_paid_usdt": Decimal("0"),
        }
        result = manage_position_once(
            self.client, position_state_path=self.position_path,
            daily_state_path=self.daily_path, timestamp_ms=1800000000000,
            daily_loss_limit_usdt="12",
        )
        self.assertTrue(result["daily_loss_limit_hit"])
        self.assertFalse(result["new_entries_allowed"])
        self.assertTrue(result["position_open"])
        self.client.set_position_stop_loss.assert_called_once()
        self.client.set_position_take_profit.assert_called_once()

    def test_five_positions_are_managed_independently(self):
        symbols = ["BTC-SWAP-USDT", "ETH-SWAP-USDT", "SOL-SWAP-USDT",
                   "XRP-SWAP-USDT", "DOGE-SWAP-USDT"]
        positions = []
        for symbol in symbols:
            self._seed_state(symbol)
            positions.append(dict(self.position, symbol=symbol))
        self.client.get_futures_positions.return_value = positions
        result = manage_position_once(
            self.client, position_state_path=self.position_path,
            daily_state_path=self.daily_path, timestamp_ms=1800000000000,
        )
        self.assertEqual(result["open_position_count"], 5)
        self.assertEqual({item["symbol"] for item in result["managed_positions"]}, set(symbols))
        self.assertEqual(self.client.set_position_stop_loss.call_count, 5)
        self.assertEqual(self.client.set_position_take_profit.call_count, 5)

    def test_more_than_five_positions_are_managed_without_a_count_cap(self):
        self._seed_state()
        symbols = ["ETH-SWAP-USDT", "SOL-SWAP-USDT", "XRP-SWAP-USDT",
                   "DOGE-SWAP-USDT", "BNB-SWAP-USDT"]
        self.client.get_futures_positions.return_value = [
            self.position, *[dict(self.position, symbol=symbol) for symbol in symbols]
        ]
        result = manage_position_once(
            self.client, position_state_path=self.position_path,
            daily_state_path=self.daily_path, timestamp_ms=1800000000000,
        )
        self.assertEqual(result["open_position_count"], 6)
        self.assertEqual(result["managed_position_count"], 1)
        self.assertEqual(result["unmanaged_position_count"], 5)
        self.client.set_position_stop_loss.assert_called_once()
        self.client.set_position_take_profit.assert_called_once()



if __name__ == "__main__":
    unittest.main()
