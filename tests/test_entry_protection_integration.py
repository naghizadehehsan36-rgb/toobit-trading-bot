"""Mocked end-to-end entry and fixed take-profit integration tests."""
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from toobit.client import ToobitFuturesClient


class EntryExitProtectionIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.client = ToobitFuturesClient(api_key="dummy", api_secret="dummy")
        self.contract = {
            "symbol": "BTC-SWAP-USDT", "status": "TRADING",
            "quoteAsset": "USDT", "inverse": False,
            "contractMultiplier": "0.01", "minTradePrecision": "1",
            "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.1"}],
        }

    def test_partial_fill_uses_actual_position_and_sets_minus32_sl_plus100_tp(self):
        quantity = Decimal("10")
        actual_qty = Decimal("5")
        position = {
            "symbol": "BTC-SWAP-USDT", "side": "LONG",
            "position": str(actual_qty), "avgPrice": "100.1",
            "positionValue": str(actual_qty * Decimal("0.01") * Decimal("100.1")),
            "margin": str(actual_qty * Decimal("0.01") * Decimal("100.1") / Decimal("10")),
            "marginType": "ISOLATED",
        }
        entry_response = {"executedQuantity": actual_qty, "averagePrice": Decimal("100.1")}
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {
                "TOOBIT_LIVE_TRADING_ENABLED": "true",
                "TOOBIT_POSITION_STATE_PATH": str(Path(directory) / "position.json"),
            }):
                with patch.object(self.client, "place_ioc_limit_order", return_value=entry_response), \
                     patch.object(self.client, "get_futures_positions", return_value=[position]), \
                     patch.object(self.client, "get_contract", return_value=self.contract), \
                     patch.object(self.client, "get_mark_price", return_value=Decimal("100")), \
                     patch.object(self.client, "set_position_stop_loss", return_value={"verified": True}) as stop, \
                     patch.object(self.client, "set_position_take_profit", return_value={"verified": True}) as take_profit, \
                     patch.object(self.client, "_request", return_value={"serverTime": 1800000000000}):
                    result = self.client.place_ioc_entry_and_protect(
                        symbol="BTC-SWAP-USDT", side="LONG",
                        quantity_contracts=quantity,
                        planned_total_risk_usdt="1",
                        allow_live_order=True,
                    )
                    self.assertTrue((Path(directory) / "position.json").exists())
        self.assertTrue(result["opened"])
        self.assertTrue(result["protected"])
        self.assertEqual(result["actualQuantity"], actual_qty)
        self.assertEqual(result["actualEntryPrice"], Decimal("100.1"))
        self.assertEqual(result["takeProfitROI"], Decimal("100"))
        self.assertEqual(result["stopLossROI"], Decimal("-32"))
        self.assertEqual(result["takeProfitTrigger"], "MARK_PRICE")
        self.assertTrue(result["stopLossPlaced"])
        stop.assert_called_once_with(
            "BTC-SWAP-USDT", "LONG", Decimal("96.8"), trigger_by="MARK_PRICE"
        )
        take_profit.assert_called_once_with(
            "BTC-SWAP-USDT", "LONG", Decimal("110.2"), trigger_by="MARK_PRICE"
        )
        self.assertTrue(result["stopLossPlaced"])
        self.assertTrue(result["takeProfitPlaced"])

    def test_exit_pair_verification_failure_attempts_emergency_close(self):
        position = {
            "symbol": "BTC-SWAP-USDT", "side": "SHORT",
            "position": "1", "avgPrice": "100", "positionValue": "1",
            "margin": "0.1", "marginType": "ISOLATED",
        }
        entry_response = {"executedQuantity": Decimal("1"), "averagePrice": Decimal("100")}
        with patch.dict(os.environ, {"TOOBIT_LIVE_TRADING_ENABLED": "true"}), \
             patch.object(self.client, "place_ioc_limit_order", return_value=entry_response), \
             patch.object(self.client, "get_futures_positions", return_value=[position]), \
             patch.object(self.client, "get_contract", return_value=self.contract), \
             patch.object(self.client, "get_mark_price", return_value=Decimal("100")), \
             patch.object(self.client, "set_position_stop_loss", side_effect=RuntimeError("stop read-back mismatch")), \
             patch.object(self.client, "cancel_position_exit_orders", return_value={"exit_orders_active": False}), \
             patch.object(self.client, "flash_close_position", return_value={"closed": True}) as close:
            result = self.client.place_ioc_entry_and_protect(
                symbol="BTC-SWAP-USDT", side="SHORT",
                quantity_contracts="1", planned_total_risk_usdt="1",
                allow_live_order=True,
            )
        self.assertTrue(result["opened"])
        self.assertFalse(result["protected"])
        self.assertTrue(result["emergencyClosed"])
        close.assert_called_once_with("BTC-SWAP-USDT", "SHORT")


if __name__ == "__main__":
    unittest.main()
