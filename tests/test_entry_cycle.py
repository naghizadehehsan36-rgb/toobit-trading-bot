import json
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from toobit.strategy_state import empty_state as empty_supertrend_state, save_strategy_state
from toobit.ensemble_state import empty_state as empty_ensemble_state, save_state as save_ensemble_state

from toobit.portfolio import (
    OrderCapacityError, _account_metrics, _gross_exposure, _bot_gross_exposure,
    _shared_risk_assessment, _quantity_for_notional,
    _run_supertrend_bollinger_cycle, run_portfolio_cycle,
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

    @patch("toobit.portfolio.run_scan")
    def test_live_cycle_opens_long_strategy_position_at_one_x(self, scan):
        scan.return_value = self.scan
        client = Mock()
        client.get_futures_positions.return_value = []
        client.get_futures_balance.return_value = [{
            "coin": "USDT", "equity": "1000", "availableBalance": "1000",
        }]
        client.get_daily_risk_snapshot.return_value = {
            "realized_pnl_usdt": Decimal("0"),
            "unrealized_pnl_usdt": Decimal("0"),
            "fees_usdt": Decimal("0"),
            "funding_paid_usdt": Decimal("0"),
        }
        client.get_account_leverage.return_value = {"marginType": "ISOLATED", "leverage": "1"}
        client.get_mark_price.return_value = Decimal("100")
        client.get_contract.return_value = {
            "contractMultiplier": "1",
            "minTradePrecision": "0.1",
            "filters": [{"filterType": "LOT_SIZE", "minQty": "0.1", "stepSize": "0.1"}],
        }
        position = {
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "2",
            "avgPrice": "100", "leverage": "1", "positionValue": "200",
            "margin": "200", "marginType": "ISOLATED", "unrealizedPnL": "0",
        }
        def submit(**kwargs):
            client.get_futures_positions.return_value = [position]
            return {"executedQuantity": Decimal("2"), "averageFillPrice": Decimal("100"), "status": "FILLED"}
        client.place_ioc_limit_order.side_effect = submit

        with patch.dict(os.environ, {
            "TOOBIT_LIVE_TRADING_ENABLED": "true",
            "TOOBIT_AUTO_ENTRY_ENABLED": "true",
            "TOOBIT_STRATEGY_STATE_PATH": self.state_path,
        }, clear=False):
            result = run_portfolio_cycle(client)

        self.assertEqual(result["mode"], "STRATEGY_PORTFOLIO_RECONCILED")
        self.assertEqual(result["entry_orders_sent"], 1)
        self.assertEqual(result["opened_positions"][0]["symbol"], "BTC-SWAP-USDT")
        client.place_ioc_limit_order.assert_called_once()
        order_kwargs = client.place_ioc_limit_order.call_args.kwargs
        self.assertEqual(order_kwargs["side"], "LONG")
        self.assertIsNone(order_kwargs["planned_total_risk_usdt"])
        self.assertEqual(order_kwargs["max_slippage"], Decimal("0.00045"))
        client.place_ioc_entry_and_protect.assert_not_called()
        client.set_position_stop_loss.assert_not_called()
        client.set_position_take_profit.assert_not_called()
        saved = json.loads(Path(self.state_path).read_text())
        self.assertEqual(saved["positions"]["BTC-SWAP-USDT|LONG"]["quantity_contracts"], "2")

    @patch("toobit.portfolio.run_scan")
    def test_manager_closes_strategy_long_when_daily_signal_fails(self, scan):
        scan.return_value = {
            **self.scan,
            "all_symbol_signals": [{**self.signal, "long_signal": False, "side": None}],
            "all_signal_candidates": [],
        }
        Path(self.state_path).write_text(json.dumps({
            "version": 1,
            "last_processed_session_ms": 0,
            "positions": {
                "BTC-SWAP-USDT|LONG": {
                    "symbol": "BTC-SWAP-USDT", "side": "LONG",
                    "quantity_contracts": "2", "entry_price": "100", "opened_at_ms": 1,
                }
            },
        }))
        position = {
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "2",
            "avgPrice": "100", "leverage": "1", "positionValue": "200",
            "margin": "200", "marginType": "ISOLATED", "unrealizedPnL": "0",
        }
        client = Mock()
        client.get_futures_positions.side_effect = [[position], [position], [], []]
        client.close_position_with_ioc_and_preserve_stop.return_value = {"closed": True}
        with patch.dict(os.environ, {
            "TOOBIT_LIVE_TRADING_ENABLED": "true",
            "TOOBIT_AUTO_ENTRY_ENABLED": "false",
            "TOOBIT_STRATEGY_STATE_PATH": self.state_path,
        }, clear=False):
            result = run_portfolio_cycle(client, allow_entries=False, allow_exits=True)
        self.assertEqual(result["mode"], "STRATEGY_EXIT_RECONCILIATION")
        self.assertEqual(len(result["closed_positions"]), 1)
        client.close_position_with_ioc_and_preserve_stop.assert_called_once_with(
            "BTC-SWAP-USDT", "LONG", allow_live_close=True, require_stop=False,
            require_isolated=True, max_slippage=Decimal("0.00045"),
        )
        client.flash_close_position.assert_not_called()
        client.cancel_position_exit_orders.assert_called_once_with("BTC-SWAP-USDT", "LONG")
        client.set_position_stop_loss.assert_not_called()
        client.set_position_take_profit.assert_not_called()
        saved = json.loads(Path(self.state_path).read_text())
        self.assertEqual(saved["positions"], {})

    @patch("toobit.portfolio.run_scan")
    def test_legacy_momentum_position_blocks_new_strategy_entries(self, scan):
        scan.return_value = self.scan
        legacy_path = str(Path(self.tmp.name) / "open_position.json")
        Path(legacy_path).write_text(json.dumps({
            "version": 2,
            "positions": {
                "AVAAI-SWAP-USDT|SHORT": {
                    "version": 2, "symbol": "AVAAI-SWAP-USDT", "side": "SHORT",
                    "quantity_contracts": "2", "entry_price": "1",
                    "opened_at_ms": 1, "peak_roi_percent": "0",
                    "stop_roi_percent": "-32", "take_profit_roi_percent": "100",
                    "stop_loss_enabled": True,
                }
            },
        }))
        client = Mock()
        client.get_futures_positions.return_value = [{
            "symbol": "AVAAI-SWAP-USDT", "side": "SHORT", "position": "2",
            "positionValue": "200",
        }]
        with patch.dict(os.environ, {
            "TOOBIT_LIVE_TRADING_ENABLED": "true",
            "TOOBIT_AUTO_ENTRY_ENABLED": "true",
            "TOOBIT_STRATEGY_STATE_PATH": self.state_path,
            "TOOBIT_POSITION_STATE_PATH": legacy_path,
        }, clear=False):
            result = run_portfolio_cycle(client)
        self.assertEqual(result["mode"], "LEGACY_POSITIONS_BLOCKING_STRATEGY")
        self.assertEqual(result["legacy_positions_requiring_reconciliation"][0]["symbol"], "AVAAI-SWAP-USDT")
        client.place_ioc_limit_order.assert_not_called()
        client.get_futures_balance.assert_not_called()
        client.flash_close_position.assert_not_called()

    @patch("toobit.portfolio.run_scan")
    def test_minimum_order_over_capacity_skips_only_that_symbol_and_continues(self, scan):
        first = {**self.signal, "symbol": "AAA-SWAP-USDT"}
        second = {**self.signal, "symbol": "BBB-SWAP-USDT"}
        scan.return_value = {
            **self.scan,
            "all_symbol_signals": [first, second],
            "all_signal_candidates": [first, second],
        }
        submissions = [
            OrderCapacityError("AAA-SWAP-USDT minimum order exceeds remaining 1x capacity"),
            {
                "symbol": "BBB-SWAP-USDT", "executed_quantity": Decimal("1"),
                "average_entry_price": Decimal("100"),
            },
        ]
        with patch.dict(os.environ, {
            "TOOBIT_LIVE_TRADING_ENABLED": "true",
            "TOOBIT_AUTO_ENTRY_ENABLED": "true",
            "TOOBIT_STRATEGY_ID": "supertrend_bollinger",
            "TOOBIT_STRATEGY_STATE_PATH": self.state_path,
        }, clear=False), \
             patch("toobit.portfolio._open_positions", return_value=[]), \
             patch("toobit.portfolio._reconcile_legacy_positions", return_value=[]), \
             patch("toobit.portfolio._account_metrics", return_value=(Decimal("1000"), Decimal("1000"))), \
             patch("toobit.portfolio._bot_gross_exposure", return_value=Decimal("0")), \
             patch("toobit.portfolio._gross_exposure", return_value=Decimal("0")), \
             patch("toobit.portfolio._submit_strategy_order", side_effect=submissions) as submit:
            result = _run_supertrend_bollinger_cycle(Mock())

        self.assertEqual(result["mode"], "STRATEGY_PORTFOLIO_RECONCILED")
        self.assertEqual(result["entry_orders_sent"], 1)
        self.assertEqual(result["not_traded_opportunities"][0]["symbol"], "AAA-SWAP-USDT")
        self.assertEqual(result["opened_positions"][0]["symbol"], "BBB-SWAP-USDT")
        self.assertEqual(submit.call_count, 2)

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

    def test_bot_gross_exposure_ignores_manual_positions_but_counts_both_strategy_owners(self):
        super_path = str(Path(self.tmp.name) / "supertrend.json")
        ensemble_path = str(Path(self.tmp.name) / "ensemble.json")
        super_state = empty_supertrend_state()
        super_state["positions"] = {"ETH-SWAP-USDT|LONG": {
            "symbol": "ETH-SWAP-USDT", "side": "LONG", "quantity_contracts": "1",
            "entry_price": "100", "opened_at_ms": 1,
        }}
        ensemble_state = empty_ensemble_state()
        ensemble_state["positions"] = {"SOL-SWAP-USDT|SHORT": {
            "symbol": "SOL-SWAP-USDT", "side": "SHORT", "quantity_contracts": "2",
            "entry_price": "100",
        }}
        save_strategy_state(super_path, super_state)
        save_ensemble_state(ensemble_path, ensemble_state)
        positions = [
            {"symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "1", "positionValue": "900"},
            {"symbol": "ETH-SWAP-USDT", "side": "LONG", "position": "1", "positionValue": "100"},
            {"symbol": "SOL-SWAP-USDT", "side": "SHORT", "position": "2", "positionValue": "200"},
        ]
        client = Mock()
        with patch.dict(os.environ, {
            "TOOBIT_SUPERTREND_BOLLINGER_STATE_PATH": super_path,
            "TOOBIT_ENSEMBLE_TREND_FOLLOWING_STATE_PATH": ensemble_path,
        }, clear=False):
            self.assertEqual(_bot_gross_exposure(client, positions), Decimal("300"))

    def test_isolated_strategy_counts_only_its_own_state_namespace(self):
        super_path = str(Path(self.tmp.name) / "supertrend.json")
        ensemble_path = str(Path(self.tmp.name) / "ensemble.json")
        super_state = empty_supertrend_state()
        super_state["positions"] = {"ETH-SWAP-USDT|LONG": {
            "symbol": "ETH-SWAP-USDT", "side": "LONG",
            "quantity_contracts": "1", "entry_price": "100", "opened_at_ms": 1,
        }}
        ensemble_state = empty_ensemble_state()
        ensemble_state["positions"] = {"SOL-SWAP-USDT|SHORT": {
            "symbol": "SOL-SWAP-USDT", "side": "SHORT",
            "quantity_contracts": "2", "entry_price": "100",
        }}
        save_strategy_state(super_path, super_state)
        save_ensemble_state(ensemble_path, ensemble_state)
        positions = [
            {"symbol": "ETH-SWAP-USDT", "side": "LONG", "position": "1", "positionValue": "100"},
            {"symbol": "SOL-SWAP-USDT", "side": "SHORT", "position": "2", "positionValue": "200"},
        ]
        client = Mock()
        env = {
            "TOOBIT_SUPERTREND_BOLLINGER_STATE_PATH": super_path,
            "TOOBIT_ENSEMBLE_TREND_FOLLOWING_STATE_PATH": ensemble_path,
            "TOOBIT_STRATEGY_ID": "supertrend_bollinger",
        }
        with patch.dict(os.environ, env, clear=False):
            self.assertEqual(_bot_gross_exposure(client, positions), Decimal("100"))
        env["TOOBIT_STRATEGY_ID"] = "ensemble_trend_following"
        with patch.dict(os.environ, env, clear=False):
            self.assertEqual(_bot_gross_exposure(client, positions), Decimal("200"))

    def test_shared_risk_capacity_is_not_consumed_by_manual_position(self):
        super_path = str(Path(self.tmp.name) / "supertrend.json")
        ensemble_path = str(Path(self.tmp.name) / "ensemble.json")
        super_state = empty_supertrend_state()
        super_state["positions"] = {"ETH-SWAP-USDT|LONG": {
            "symbol": "ETH-SWAP-USDT", "side": "LONG", "quantity_contracts": "1",
            "entry_price": "100", "opened_at_ms": 1,
        }}
        save_strategy_state(super_path, super_state)
        save_ensemble_state(ensemble_path, empty_ensemble_state())
        client = Mock()
        client.get_futures_positions.return_value = [
            {"symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "1", "positionValue": "900"},
            {"symbol": "ETH-SWAP-USDT", "side": "LONG", "position": "1", "positionValue": "100"},
        ]
        client.get_futures_balance.return_value = [{"coin": "USDT", "equity": "1000", "availableBalance": "400"}]
        client.get_daily_risk_snapshot.return_value = {
            "realized_pnl_usdt": Decimal("0"), "unrealized_pnl_usdt": Decimal("0"),
            "fees_usdt": Decimal("0"), "funding_paid_usdt": Decimal("0"),
        }
        with patch.dict(os.environ, {
            "TOOBIT_SUPERTREND_BOLLINGER_STATE_PATH": super_path,
            "TOOBIT_ENSEMBLE_TREND_FOLLOWING_STATE_PATH": ensemble_path,
        }, clear=False):
            risk = _shared_risk_assessment(client)
        self.assertEqual(risk["gross_exposure_usdt"], Decimal("100"))
        self.assertEqual(risk["account_total_gross_exposure_usdt"], Decimal("1000"))
        self.assertEqual(risk["gross_capacity_usdt"], Decimal("900"))
        self.assertEqual(risk["manual_or_untracked_position_count"], 1)
        self.assertTrue(risk["new_risk_capacity_available"])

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
