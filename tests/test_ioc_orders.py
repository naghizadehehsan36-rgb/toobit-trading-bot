import hashlib
import hmac
import json
import os
import unittest
from decimal import Decimal
from unittest.mock import Mock, patch

from toobit.client import ToobitFuturesClient
from toobit.execution_guard import build_ioc_limit_plan


class IocLimitPlanTests(unittest.TestCase):
    def test_long_price_is_capped_and_rounded_down_to_tick(self):
        plan = build_ioc_limit_plan(
            side="LONG", contracts="1", contract_multiplier="1",
            bids=[["99.9", "20"]], asks=[["100", "5"], ["100.1", "5"]],
            price_tick="0.1",
        )
        self.assertEqual(plan.exchange_side, "BUY")
        self.assertEqual(plan.limit_price, Decimal("100.3"))
        self.assertLessEqual(plan.max_slippage_pct, Decimal("0.30"))

    def test_short_price_is_capped_and_rounded_up_to_tick(self):
        plan = build_ioc_limit_plan(
            side="SHORT", contracts="1", contract_multiplier="1",
            bids=[["100", "5"], ["99.9", "5"]], asks=[["100.1", "20"]],
            price_tick="0.1",
        )
        self.assertEqual(plan.exchange_side, "SELL")
        self.assertEqual(plan.limit_price, Decimal("99.7"))
        self.assertLessEqual(plan.max_slippage_pct, Decimal("0.30"))

    def test_rejects_tick_that_cannot_make_order_marketable_inside_cap(self):
        with self.assertRaises(ValueError):
            build_ioc_limit_plan(
                side="LONG", contracts="1", contract_multiplier="1",
                bids=[["100.4", "20"]], asks=[["100.5", "5"]],
                price_tick="1",
            )


class IocOrderClientTests(unittest.TestCase):
    def setUp(self):
        self.client = ToobitFuturesClient(api_key="key", api_secret="secret")
        self.contract = {
            "symbol": "BTC-SWAP-USDT", "status": "TRADING",
            "quoteAsset": "USDT", "inverse": False,
            "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.1",
                 "minPrice": "0.1", "maxPrice": "100000"},
                {"filterType": "LOT_SIZE", "minQty": "0.1", "stepSize": "0.1"},
            ],
            "contractMultiplier": "1", "minTradePrecision": "0.1",
        }
        self.book = {
            "t": 100000,
            "b": [["99.9", "20"]],
            "a": [["100", "5"], ["100.1", "5"]],
        }

    def _order(self, status="FILLED", executed="1", average="100.1"):
        return {
            "symbol": "BTC-SWAP-USDT", "clientOrderId": "bot-ioc-test",
            "side": "BUY", "positionSide": "LONG", "type": "LIMIT",
            "timeInForce": "IOC", "status": status, "origQty": "1",
            "executedQty": executed, "avgPrice": average, "price": "100.3",
        }

    def _mock_order_lookup(self, **kwargs):
        return {**self._order(), "clientOrderId": kwargs["client_order_id"]}

    def _mock_partial_order_lookup(self, **kwargs):
        return {
            **self._order("CANCELED", "0.4", "100.1"),
            "clientOrderId": kwargs["client_order_id"],
        }

    @patch.dict(os.environ, {"TOOBIT_LIVE_TRADING_ENABLED": "true"})
    def test_ioc_order_is_sent_and_fill_is_reconciled(self):
        with patch.object(self.client, "get_daily_risk_snapshot", return_value={
            "realized_pnl_usdt": Decimal("0"), "unrealized_pnl_usdt": Decimal("0"),
            "fees_usdt": Decimal("0"), "funding_paid_usdt": Decimal("0"),
        }), \
             patch.object(self.client, "get_contract", return_value=self.contract), \
             patch.object(self.client, "get_order_book_snapshot", return_value=(self.book, 500)), \
             patch.object(self.client, "get_account_leverage", return_value={"marginType": "ISOLATED"}), \
             patch.object(self.client, "get_futures_positions", return_value=[]), \
             patch.object(self.client, "get_open_regular_orders", return_value=[]), \
             patch.object(self.client, "get_open_algo_orders", return_value=[]), \
             patch.object(self.client, "_request", return_value={}) as submit, \
             patch.object(self.client, "get_regular_order", side_effect=self._mock_order_lookup):
            result = self.client.place_ioc_limit_order(
                symbol="BTC-SWAP-USDT", side="LONG", quantity_contracts="1",
                planned_total_risk_usdt="0.20", allow_live_order=True,
            )
        self.assertEqual(result["executedQuantity"], Decimal("1"))
        body = submit.call_args.args[2]
        self.assertEqual(body["type"], "LIMIT")
        self.assertEqual(body["timeInForce"], "IOC")
        self.assertEqual(body["price"], "100.3")

    @patch.dict(os.environ, {"TOOBIT_LIVE_TRADING_ENABLED": "true"})
    def test_ioc_partial_fill_is_reported_and_never_retried(self):
        with patch.object(self.client, "get_daily_risk_snapshot", return_value={
            "realized_pnl_usdt": Decimal("0"), "unrealized_pnl_usdt": Decimal("0"),
            "fees_usdt": Decimal("0"), "funding_paid_usdt": Decimal("0"),
        }), \
             patch.object(self.client, "get_contract", return_value=self.contract), \
             patch.object(self.client, "get_order_book_snapshot", return_value=(self.book, 500)), \
             patch.object(self.client, "get_account_leverage", return_value={"marginType": "ISOLATED"}), \
             patch.object(self.client, "get_futures_positions", return_value=[]), \
             patch.object(self.client, "get_open_regular_orders", return_value=[]), \
             patch.object(self.client, "get_open_algo_orders", return_value=[]), \
             patch.object(self.client, "_request", return_value={}) as submit, \
             patch.object(self.client, "get_regular_order", side_effect=self._mock_partial_order_lookup):
            result = self.client.place_ioc_limit_order(
                symbol="BTC-SWAP-USDT", side="LONG", quantity_contracts="1",
                planned_total_risk_usdt="0.20", allow_live_order=True,
            )
        self.assertTrue(result["partialFill"])
        self.assertEqual(result["executedQuantity"], Decimal("0.4"))
        submit.assert_called_once()

    @patch.dict(os.environ, {"TOOBIT_LIVE_TRADING_ENABLED": "false"})
    def test_live_gate_closed_without_submitting(self):
        with patch.object(self.client, "_request") as submit:
            with self.assertRaises(Exception):
                self.client.place_ioc_limit_order(
                    symbol="BTC-SWAP-USDT", side="LONG", quantity_contracts="1",
                    planned_total_risk_usdt="0.20", allow_live_order=True,
                )
        submit.assert_not_called()

    @patch.dict(os.environ, {"TOOBIT_LIVE_TRADING_ENABLED": "true"})
    def test_daily_loss_limit_blocks_ioc_at_twelve_dollars_before_any_order_submission(self):
        with patch.object(self.client, "get_daily_risk_snapshot", return_value={
            "realized_pnl_usdt": Decimal("-12.00"), "unrealized_pnl_usdt": Decimal("0"),
            "fees_usdt": Decimal("0"), "funding_paid_usdt": Decimal("0"),
        }), patch.object(self.client, "_request") as submit:
            with self.assertRaises(Exception):
                self.client.place_ioc_limit_order(
                    symbol="BTC-SWAP-USDT", side="LONG", quantity_contracts="1",
                    planned_total_risk_usdt="0.20", allow_live_order=True,
                )
        submit.assert_not_called()

    @patch.dict(os.environ, {"TOOBIT_LIVE_TRADING_ENABLED": "true"})
    def test_second_position_allowed_when_first_is_protected_on_another_symbol(self):
        existing = [{"symbol": "ETH-SWAP-USDT", "side": "LONG", "position": "1"}]
        with patch.object(self.client, "get_daily_risk_snapshot", return_value={
            "realized_pnl_usdt": Decimal("0"), "unrealized_pnl_usdt": Decimal("0"),
            "fees_usdt": Decimal("0"), "funding_paid_usdt": Decimal("0"),
        }), \
             patch.object(self.client, "get_contract", return_value=self.contract), \
             patch.object(self.client, "get_order_book_snapshot", return_value=(self.book, 500)), \
             patch.object(self.client, "get_account_leverage", return_value={"marginType": "ISOLATED"}), \
             patch.object(self.client, "get_futures_positions", return_value=existing), \
             patch.object(self.client, "get_open_regular_orders", return_value=[]), \
             patch.object(self.client, "get_open_algo_orders", side_effect=[
                 [], [{"symbol": "ETH-SWAP-USDT", "positionSide": "LONG"}]
             ]), \
             patch.object(self.client, "_request", return_value={}) as submit, \
             patch.object(self.client, "get_regular_order", side_effect=self._mock_order_lookup):
            result = self.client.place_ioc_limit_order(
                symbol="BTC-SWAP-USDT", side="LONG", quantity_contracts="1",
                planned_total_risk_usdt="0.20", allow_live_order=True,
            )
        self.assertEqual(result["executedQuantity"], Decimal("1"))
        submit.assert_called_once()

    @patch.dict(os.environ, {"TOOBIT_LIVE_TRADING_ENABLED": "true"})
    def test_fifth_position_allowed_when_four_are_open(self):
        existing = [
            {"symbol": "ETH-SWAP-USDT", "side": "LONG", "position": "1"},
            {"symbol": "SOL-SWAP-USDT", "side": "SHORT", "position": "2"},
            {"symbol": "XRP-SWAP-USDT", "side": "LONG", "position": "3"},
            {"symbol": "DOGE-SWAP-USDT", "side": "SHORT", "position": "4"},
        ]
        protections = [
            {"symbol": row["symbol"], "positionSide": row["side"]}
            for row in existing
        ]
        with patch.object(self.client, "get_daily_risk_snapshot", return_value={
            "realized_pnl_usdt": Decimal("0"), "unrealized_pnl_usdt": Decimal("0"),
            "fees_usdt": Decimal("0"), "funding_paid_usdt": Decimal("0"),
        }), \
             patch.object(self.client, "get_contract", return_value=self.contract), \
             patch.object(self.client, "get_order_book_snapshot", return_value=(self.book, 500)), \
             patch.object(self.client, "get_account_leverage", return_value={"marginType": "ISOLATED"}), \
             patch.object(self.client, "get_futures_positions", return_value=existing), \
             patch.object(self.client, "get_open_regular_orders", return_value=[]), \
             patch.object(self.client, "get_open_algo_orders", side_effect=[[], protections]), \
             patch.object(self.client, "_request", return_value={}) as submit, \
             patch.object(self.client, "get_regular_order", side_effect=self._mock_order_lookup):
            result = self.client.place_ioc_limit_order(
                symbol="BTC-SWAP-USDT", side="LONG", quantity_contracts="1",
                planned_total_risk_usdt="0.20", allow_live_order=True,
            )
        self.assertEqual(result["executedQuantity"], Decimal("1"))
        submit.assert_called_once()

    @patch.dict(os.environ, {"TOOBIT_LIVE_TRADING_ENABLED": "true"})
    def test_five_existing_positions_do_not_trigger_a_count_cap(self):
        existing = [
            {"symbol": "ETH-SWAP-USDT", "side": "LONG", "position": "1"},
            {"symbol": "SOL-SWAP-USDT", "side": "SHORT", "position": "2"},
            {"symbol": "XRP-SWAP-USDT", "side": "LONG", "position": "3"},
            {"symbol": "DOGE-SWAP-USDT", "side": "SHORT", "position": "4"},
            {"symbol": "BNB-SWAP-USDT", "side": "LONG", "position": "5"},
        ]
        with patch.object(self.client, "get_daily_risk_snapshot", return_value={
            "realized_pnl_usdt": Decimal("0"), "unrealized_pnl_usdt": Decimal("0"),
            "fees_usdt": Decimal("0"), "funding_paid_usdt": Decimal("0"),
        }), \
             patch.object(self.client, "get_contract", return_value=self.contract), \
             patch.object(self.client, "get_order_book_snapshot", return_value=(self.book, 500)), \
             patch.object(self.client, "get_account_leverage", return_value={"marginType": "ISOLATED"}), \
             patch.object(self.client, "get_futures_positions", return_value=existing), \
             patch.object(self.client, "get_open_regular_orders", return_value=[]), \
             patch.object(self.client, "get_open_algo_orders", side_effect=[[], []]), \
             patch.object(self.client, "_request", return_value={}) as submit, \
             patch.object(self.client, "get_regular_order", side_effect=self._mock_order_lookup):
            result = self.client.place_ioc_limit_order(
                symbol="BTC-SWAP-USDT", side="LONG", quantity_contracts="1",
                planned_total_risk_usdt="0.20", allow_live_order=True,
            )
        self.assertEqual(result["executedQuantity"], Decimal("1"))
        submit.assert_called_once()

    @patch.dict(os.environ, {"TOOBIT_LIVE_TRADING_ENABLED": "true"})
    def test_slow_order_book_refused_before_submission(self):
        with patch.object(self.client, "get_daily_risk_snapshot", return_value={
            "realized_pnl_usdt": Decimal("0"), "unrealized_pnl_usdt": Decimal("0"),
            "fees_usdt": Decimal("0"), "funding_paid_usdt": Decimal("0"),
        }), \
             patch.object(self.client, "get_contract", return_value=self.contract), \
             patch.object(self.client, "get_account_leverage", return_value={"marginType": "ISOLATED"}), \
             patch.object(self.client, "get_order_book_snapshot", return_value=(self.book, 2001)), \
             patch.object(self.client, "_request") as submit:
            with self.assertRaises(Exception):
                self.client.place_ioc_limit_order(
                    symbol="BTC-SWAP-USDT", side="LONG", quantity_contracts="1",
                    planned_total_risk_usdt="0.20", allow_live_order=True,
                )
        submit.assert_not_called()

    @patch.dict(os.environ, {"TOOBIT_LIVE_TRADING_ENABLED": "true"})
    def test_entry_manager_installs_and_verifies_both_mark_price_exits(self):
        position = {
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "1",
            "avgPrice": "100", "leverage": "10", "positionValue": "100",
            "margin": "10", "marginType": "ISOLATED",
        }
        with (
            patch.object(self.client, "place_ioc_limit_order", return_value={
                "executedQuantity": Decimal("1"), "averageFillPrice": Decimal("100"),
            }),
            patch.object(self.client, "get_futures_positions", return_value=[position]),
            patch.object(self.client, "get_contract", return_value=self.contract),
            patch.object(self.client, "get_mark_price", return_value=Decimal("100")),
            patch.object(self.client, "set_position_stop_loss", return_value={"verified": True}) as set_stop, 
            patch.object(self.client, "set_position_take_profit", return_value={"verified": True}) as set_tp,
            patch.object(self.client, "_request", return_value={"serverTime": 1700000000000}),
            patch("toobit.client.save_position_state") as save_state,
        ):
            result = self.client.place_ioc_entry_and_protect(
                symbol="BTC-SWAP-USDT", side="LONG", quantity_contracts="1",
                planned_total_risk_usdt="0.20", allow_live_order=True,
            )
        self.assertTrue(result["protected"])
        self.assertEqual(result["stopLossPrice"], Decimal("96.8"))
        self.assertEqual(result["stopLossROI"], Decimal("-32"))
        self.assertEqual(result["takeProfitPrice"], Decimal("110.0"))
        self.assertEqual(result["takeProfitROI"], Decimal("100"))
        self.assertTrue(result["stopLossPlaced"])
        save_state.assert_called_once()
        set_stop.assert_called_once_with(
            "BTC-SWAP-USDT", "LONG", Decimal("96.8"), trigger_by="MARK_PRICE"
        )
        set_tp.assert_called_once_with(
            "BTC-SWAP-USDT", "LONG", Decimal("110.0"), trigger_by="MARK_PRICE"
        )

    @patch.dict(os.environ, {"TOOBIT_LIVE_TRADING_ENABLED": "true"})
    def test_entry_manager_emergency_closes_if_either_exit_verification_fails(self):
        position = {
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "1",
            "avgPrice": "100", "leverage": "10", "positionValue": "100",
            "margin": "10", "marginType": "ISOLATED",
        }
        with (
            patch.object(self.client, "place_ioc_limit_order", return_value={
                "executedQuantity": Decimal("1"), "averageFillPrice": Decimal("100"),
            }),
            patch.object(self.client, "get_futures_positions", return_value=[position]),
            patch.object(self.client, "get_contract", return_value=self.contract),
            patch.object(self.client, "get_mark_price", return_value=Decimal("100")),
            patch.object(self.client, "set_position_stop_loss", side_effect=RuntimeError("stop verification rejected")),
            patch.object(self.client, "cancel_position_exit_orders", return_value={"exit_orders_active": False}),
            patch.object(self.client, "flash_close_position", return_value={"closed": True}) as close,
        ):
            result = self.client.place_ioc_entry_and_protect(
                symbol="BTC-SWAP-USDT", side="LONG", quantity_contracts="1",
                planned_total_risk_usdt="0.20", allow_live_order=True,
            )
        self.assertTrue(result["emergencyClosed"])
        close.assert_called_once_with("BTC-SWAP-USDT", "LONG")

    def test_v2_json_signature_uses_query_plus_exact_compact_body(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"code":200,"msg":"success","data":{"ok":true}}'
        with patch("toobit.client.urlopen", return_value=response) as opener, \
             patch("toobit.client.time.time", return_value=1700000000.0):
            result = self.client._request_v2_json(
                "POST", "/api/v2/futures/order",
                {"symbol": "BTC-SWAP-USDT", "type": "LIMIT"},
            )
        request = opener.call_args.args[0]
        raw_body = request.data.decode()
        query = request.full_url.split("?", 1)[1].split("&signature=", 1)[0]
        expected = hmac.new(
            b"secret", (query + raw_body).encode(), hashlib.sha256
        ).hexdigest()
        self.assertIn("signature=" + expected, request.full_url)
        self.assertEqual(raw_body, json.dumps(
            {"symbol": "BTC-SWAP-USDT", "type": "LIMIT"},
            separators=(",", ":"), ensure_ascii=False,
        ))
        self.assertEqual(result, {"ok": True})


if __name__ == "__main__":
    unittest.main()
