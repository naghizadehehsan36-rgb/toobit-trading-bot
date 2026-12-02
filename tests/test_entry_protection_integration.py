"""Mocked end-to-end entry and take-profit integration tests.

No network calls or live orders are made. Exchange mutations/read-backs are
stubbed while sizing, IOC limit planning, and entry-protection orchestration
remain under test.
"""
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from toobit.client import ToobitFuturesClient
from toobit.execution_guard import build_ioc_limit_plan
from toobit.leverage import tiers_from_risk_limits
from toobit.sizing import calculate_cost_aware_position_plan


class EntryProtectionIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.client = ToobitFuturesClient(api_key="dummy", api_secret="dummy")
        self.contract = {
            "symbol": "BTC-SWAP-USDT",
            "status": "TRADING",
            "quoteAsset": "USDT",
            "inverse": False,
            "contractMultiplier": "0.01",
            "minTradePrecision": "1",
            "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                {"filterType": "LOT_SIZE", "minQty": "0.01", "stepSize": "0.01"},
            ],
        }
        self.tiers = tiers_from_risk_limits(
            [
                {"level": 1, "quantity": "100", "maxLeverage": 50},
                {"level": 2, "quantity": "500", "maxLeverage": 20},
                {"level": 3, "quantity": "1000", "maxLeverage": 10},
            ],
            "0.01", "100",
        )

    def _cost_aware_plan(self):
        return calculate_cost_aware_position_plan(
            symbol="BTC-SWAP-USDT",
            risk_budget_usdt="0.25",
            available_margin_usdt="100",
            max_margin_fraction="0.5",
            entry_price="100",
            contract_multiplier="0.01",
            quantity_step="1",
            minimum_quantity="1",
            leverage_tiers=self.tiers,
            entry_fee_rate="0.0005",
            exit_fee_rate="0.0005",
            slippage_rate_per_leg="0.003",
            funding_rate_per_period="0.0001",
            funding_periods_reserved=3,
        )

    def test_cost_sized_ioc_plan_and_actual_partial_fill_get_mark_price_take_profit(self):
        plan = self._cost_aware_plan()
        self.assertLessEqual(plan.total_planned_risk_usdt, Decimal("0.25"))

        quantity = plan.position.quantity_contracts
        # Build the actual exchange-facing price cap from a synthetic book.
        # Large visible same-side depth ensures the 3x rule is exercised.
        book = {
            "b": [["99.9", "10000"]],
            "a": [["100", "10000"]],
        }
        ioc = build_ioc_limit_plan(
            side="LONG",
            contracts=quantity,
            contract_multiplier="0.01",
            bids=book["b"], asks=book["a"],
            price_tick="0.1",
            max_slippage="0.003",
            min_depth_multiple="3",
        )
        self.assertEqual(ioc.exchange_side, "BUY")
        self.assertEqual(ioc.position_side, "LONG")
        self.assertLessEqual(ioc.limit_price, Decimal("100.3"))

        # The IOC only partially fills. Protection must use exchange-reported
        # quantity/average price, not the originally requested quantity.
        actual_qty = quantity / 2
        position = {
            "symbol": "BTC-SWAP-USDT",
            "side": "LONG",
            "position": str(actual_qty),
            "avgPrice": "100.1",
            "positionValue": str(actual_qty * Decimal("0.01") * Decimal("100.1")),
            "margin": str(actual_qty * Decimal("0.01") * Decimal("100.1") / Decimal("10")),
            "marginType": "ISOLATED",
        }
        entry_response = {
            "executedQuantity": actual_qty,
            "averagePrice": Decimal("100.1"),
            "status": "PARTIALLY_FILLED",
            "clientOrderId": "mock-ioc-1",
        }

        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(os.environ, {
                 "TOOBIT_LIVE_TRADING_ENABLED": "true",
                 "TOOBIT_POSITION_STATE_PATH": str(Path(directory) / "position.json"),
             }), \
             patch.object(self.client, "place_ioc_limit_order", return_value=entry_response) as entry, \
             patch.object(self.client, "get_futures_positions", return_value=[position]), \
             patch.object(self.client, "get_contract", return_value=self.contract), \
             patch.object(self.client, "set_position_take_profit", return_value={"verified": True}) as tp, \\\n             patch.object(self.client, "cancel_position_stop_losses", return_value={"stop_loss_active": False, "canceled_stop_loss_order_ids": []}) as cleanup, \\\n             patch.object(self.client, "get_mark_price", return_value=Decimal("100")) as mark, \
             patch.object(self.client, "_request", return_value={"serverTime": 1800000000000}):
            result = self.client.place_ioc_entry_and_protect(
                symbol="BTC-SWAP-USDT",
                side="LONG",
                quantity_contracts=quantity,
                planned_total_risk_usdt=plan.total_planned_risk_usdt,
                allow_live_order=True,
            )
            entry.assert_called_once_with(
                symbol="BTC-SWAP-USDT",
                side="LONG",
                quantity_contracts=quantity,
                planned_total_risk_usdt=plan.total_planned_risk_usdt,
                allow_live_order=True,
            )
            self.assertTrue(result["opened"])
            self.assertTrue(result["protected"])
            self.assertEqual(result["actualQuantity"], actual_qty)
            self.assertEqual(result["actualEntryPrice"], Decimal("100.1"))
            self.assertEqual(result["stopTrigger"], "MARK_PRICE")
            stop.assert_called_once()
            self.assertEqual(stop.call_args.args[:2], ("BTC-SWAP-USDT", "LONG"))
            self.assertEqual(stop.call_args.kwargs["trigger_by"], "MARK_PRICE")
            self.assertTrue((Path(directory) / "position.json").exists())

    def test_take_profit_verification_failure_attempts_emergency_close(self):
        plan = self._cost_aware_plan()
        position = {
            "symbol": "BTC-SWAP-USDT",
            "side": "SHORT",
            "position": "1",
            "avgPrice": "100",
            "positionValue": "1",
            "margin": "0.1",
            "marginType": "ISOLATED",
        }
        entry_response = {"executedQuantity": Decimal("1"), "averagePrice": Decimal("100")}
        with patch.dict(os.environ, {"TOOBIT_LIVE_TRADING_ENABLED": "true"}), \
             patch.object(self.client, "place_ioc_limit_order", return_value=entry_response), \
             patch.object(self.client, "get_futures_positions", return_value=[position]), \
             patch.object(self.client, "get_contract", return_value=self.contract), \
             patch.object(self.client, "set_position_take_profit", side_effect=RuntimeError("read-back mismatch")), \\\n             patch.object(self.client, "get_mark_price", return_value=Decimal("100")), \\\n             patch.object(self.client, "cancel_position_exit_orders", return_value={"exit_orders_active": False}), \
             patch.object(self.client, "flash_close_position", return_value={"closed": True}) as close:
            result = self.client.place_ioc_entry_and_protect(
                symbol="BTC-SWAP-USDT",
                side="SHORT",
                quantity_contracts="1",
                planned_total_risk_usdt=plan.total_planned_risk_usdt,
                allow_live_order=True,
            )
        self.assertTrue(result["opened"])
        self.assertFalse(result["protected"])
        self.assertTrue(result["emergencyClosed"])
        close.assert_called_once_with("BTC-SWAP-USDT", "SHORT")


if __name__ == "__main__":
    unittest.main()
