from datetime import datetime, timezone
from decimal import Decimal
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from toobit.b_balanced_3x import (
    BBalancedRunner, MarketBar, RegimeZone, OpenPosition,
    SOURCE_CONFIG, _rsi, execute,
)


def bar(hour, *, open_=100.0, high=101.0, low=99.0, close=100.5):
    return MarketBar(
        datetime(2026, 12, 1, hour, tzinfo=timezone.utc),
        open_, high, low, close, 10.0,
    )


class BBalancedRuleTests(unittest.TestCase):
    def test_source_configuration_is_preserved(self):
        self.assertEqual(SOURCE_CONFIG["regime_rsi_period"], 20)
        self.assertEqual(SOURCE_CONFIG["regime_threshold"], 70.0)
        self.assertEqual(SOURCE_CONFIG["entry_mode"], "hybrid")
        self.assertEqual(SOURCE_CONFIG["pullback_pct"], 0.0075)
        self.assertEqual(SOURCE_CONFIG["breakout_pct"], 0.0025)
        self.assertEqual(SOURCE_CONFIG["max_entries_per_zone"], 6)
        self.assertEqual(SOURCE_CONFIG["cooldown_bars"], 2)
        self.assertEqual(SOURCE_CONFIG["hold_bars"], 24)
        self.assertEqual(SOURCE_CONFIG["exchange_leverage"], 3)
        self.assertEqual(SOURCE_CONFIG["base_frac"], 2.0)
        self.assertEqual(SOURCE_CONFIG["max_frac"], 3.0)
        self.assertEqual(SOURCE_CONFIG["alpha_stop_pct"], 0.0125)
        self.assertEqual(SOURCE_CONFIG["catastrophe_stop_pct"], 0.025)

    def test_simple_average_rsi_matches_upstream_runner(self):
        self.assertEqual(_rsi([float(x) for x in range(1, 22)], 20), 100.0)
        self.assertIsNone(_rsi([1.0] * 20, 20))

    def test_base_entry_and_next_bar_open_fill(self):
        runner = BBalancedRunner()
        runner.state.regime_active = True
        runner.state.current_zone = RegimeZone(1, bar(0).timestamp, zone_high=100.0)
        events = runner.tick(bar(1))
        self.assertTrue(any(x.startswith("ENTRY_SIGNAL type=base") for x in events))
        self.assertEqual(runner.state.position_state, "pending_entry")
        events = runner.tick(bar(2, open_=101.0, low=100.0, close=101.0))
        self.assertTrue(any(x.startswith("ENTRY_FILL") for x in events))
        self.assertEqual(runner.state.position_state, "open")
        self.assertEqual(runner.state.open_position.entry_price, 101.0)
        self.assertAlmostEqual(runner.state.open_position.alpha_stop_level, 101.0 * 0.9875)
        self.assertAlmostEqual(runner.state.open_position.catastrophe_stop_level, 101.0 * 0.975)
        self.assertEqual(runner.state.open_position.actual_frac, 2.0)

    def test_catastrophe_stop_closes_at_fixed_level(self):
        runner = BBalancedRunner()
        runner.state.position_state = "open"
        runner.state.open_position = OpenPosition(
            entry_bar_ts=bar(1).timestamp, entry_price=100.0, actual_frac=2.0,
            alpha_stop_level=98.75, catastrophe_stop_level=97.5,
            hold_target=24, quantity_contracts="2",
        )
        events = runner.tick(bar(2, low=97.0, close=97.2))
        self.assertTrue(any("reason=catastrophe_stop" in x for x in events))
        self.assertEqual(runner.state.position_state, "flat")
        self.assertEqual(runner.trades[-1].exit_price, 97.5)

    def test_alpha_stop_queues_exit_for_next_bar(self):
        runner = BBalancedRunner()
        runner.state.position_state = "open"
        runner.state.open_position = OpenPosition(
            entry_bar_ts=bar(1).timestamp, entry_price=100.0, actual_frac=2.0,
            alpha_stop_level=98.75, catastrophe_stop_level=97.5,
            hold_target=24, quantity_contracts="2",
        )
        events = runner.tick(bar(2, low=98.5, close=98.7))
        self.assertIn("ALPHA_STOP_TRIGGERED close=98.70000000", events)
        self.assertEqual(runner.state.position_state, "pending_exit")
        events = runner.tick(bar(3, open_=98.0, low=97.9, close=98.2))
        self.assertTrue(any("reason=alpha_stop" in x for x in events))
        self.assertEqual(runner.trades[-1].exit_price, 98.0)
        self.assertEqual(runner.state.position_state, "flat")

    def test_time_exit_occurs_after_24_completed_holding_bars(self):
        runner = BBalancedRunner()
        runner.state.position_state = "open"
        runner.state.open_position = OpenPosition(
            entry_bar_ts=bar(1).timestamp, entry_price=100.0, actual_frac=2.0,
            alpha_stop_level=90.0, catastrophe_stop_level=80.0,
            hold_target=24, bars_held=23, quantity_contracts="2",
        )
        events = runner.tick(bar(2, low=99.0, close=100.0))
        self.assertIn("TIME_STOP bars_held=24", events)
        self.assertEqual(runner.state.position_state, "pending_exit")

    def test_state_round_trip_preserves_rsi_and_open_position(self):
        runner = BBalancedRunner()
        runner.rsi_buffer = [float(x) for x in range(100)]
        runner.last_bar_ts = bar(1).timestamp
        runner.state.position_state = "open"
        runner.state.current_zone = RegimeZone(4, bar(0).timestamp, zone_high=120.0, entry_count=2)
        runner.state.open_position = OpenPosition(
            entry_bar_ts=bar(1).timestamp, entry_price=100.0, actual_frac=2.0,
            alpha_stop_level=98.75, catastrophe_stop_level=97.5,
            hold_target=24, zone_id=4, zone_entry_number=2,
            entry_type="reentry_pullback", quantity_contracts="3",
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "runner.json"
            runner.save(path)
            restored = BBalancedRunner.load(path)
        self.assertEqual(restored.state.position_state, "open")
        self.assertEqual(restored.state.open_position.quantity_contracts, "3")
        self.assertEqual(restored.state.current_zone.zone_id, 4)
        self.assertEqual(restored.rsi_buffer, runner.rsi_buffer)
        self.assertEqual(restored.last_bar_ts, runner.last_bar_ts)

    def test_live_reconciliation_recovers_only_a_persisted_inflight_entry(self):
        from toobit.b_balanced_3x import PendingOrder, _live_reconcile
        runner = BBalancedRunner()
        runner.last_bar_ts = bar(1).timestamp
        runner.state.position_state = "pending_entry"
        runner.state.pending_order = PendingOrder(
            "entry", 100.0, actual_frac=2.0, entry_type="base",
            zone_id=3, zone_entry_number=1,
        )
        client = Mock()
        client.get_futures_positions.return_value = [{
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "0.1",
            "avgPrice": "100", "leverage": "3",
        }]
        client.get_open_algo_orders.return_value = [{
            "symbol": "BTC-SWAP-USDT", "positionSide": "LONG", "side": "SELL",
            "type": "STOP_MARKET", "status": "ORDER_NEW",
            "triggerBy": "CONTRACT_PRICE", "stopPrice": "97.5",
            "origQty": "0.1", "orderId": "stop-1",
        }]
        execution = {"halted": False, "entry_in_flight": True, "entry_attempted": True}
        result = _live_reconcile(client, runner, execution)
        self.assertEqual(result["exchange_position"], "OPEN")
        self.assertEqual(runner.state.position_state, "open")
        self.assertEqual(runner.state.open_position.quantity_contracts, "0.1")
        self.assertFalse(execution["entry_in_flight"])
        self.assertEqual(execution["stop_order_id"], "stop-1")
        client.place_b_balanced_catastrophe_stop.assert_not_called()

    def test_live_reconciliation_refuses_unowned_manual_btc_position(self):
        from toobit.b_balanced_3x import PendingOrder, _live_reconcile
        runner = BBalancedRunner()
        runner.last_bar_ts = bar(1).timestamp
        runner.state.position_state = "pending_entry"
        runner.state.pending_order = PendingOrder("entry", 100.0, actual_frac=2.0)
        client = Mock()
        client.get_futures_positions.return_value = [{
            "symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "0.1",
            "avgPrice": "100", "leverage": "3",
        }]
        client.get_open_algo_orders.return_value = []
        execution = {"halted": False, "entry_in_flight": False, "entry_attempted": False}
        with self.assertRaises(Exception):
            _live_reconcile(client, runner, execution)
        client.place_b_balanced_catastrophe_stop.assert_not_called()

    def test_live_reconciliation_refuses_manual_short_btc_position(self):
        from toobit.b_balanced_3x import _live_reconcile
        runner = BBalancedRunner()
        client = Mock()
        client.get_futures_positions.return_value = [{
            "symbol": "BTC-SWAP-USDT", "side": "SHORT", "position": "0.1",
            "avgPrice": "100", "leverage": "3",
        }]
        with self.assertRaisesRegex(Exception, "non-LONG/manual BTC position"):
            _live_reconcile(client, runner, {"halted": False})
        client.get_open_algo_orders.assert_not_called()
        client.place_b_balanced_catastrophe_stop.assert_not_called()
        client.close_b_balanced_market_position.assert_not_called()

    def test_builtin_loader_registers_b_balanced_as_an_independent_executor(self):
        from toobit.strategies import load_builtin_strategies
        from toobit.strategies.registry import get_strategy_executor
        load_builtin_strategies()
        self.assertIs(get_strategy_executor("b_balanced_3x"), execute)

    def test_strategy_scales_to_available_equity_without_arbitrary_capital_floor(self):
        self.assertEqual(SOURCE_CONFIG["allocation_pct"], 1.0)
        self.assertEqual(SOURCE_CONFIG["base_frac"], 2.0)
        self.assertEqual(SOURCE_CONFIG["exchange_leverage"], 3)
        self.assertNotIn("min_required_usdt", SOURCE_CONFIG)
        self.assertIsNone(SOURCE_CONFIG["max_cap_usdt"])

    def test_small_account_notional_remains_proportional(self):
        available = Decimal("13.61")
        notional = available * Decimal(str(SOURCE_CONFIG["base_frac"]))
        self.assertEqual(notional, Decimal("27.22"))

    def test_catch_up_recovers_multiple_contiguous_closed_bars(self):
        from toobit.b_balanced_3x import _catch_up_bars, _parse_bar, INTERVAL_MS
        start = datetime(2026, 12, 1, 0, tzinfo=timezone.utc)
        rows = [[int(start.timestamp() * 1000 + i * INTERVAL_MS),
                 "100", "101", "99", "100", "1"] for i in range(1, 4)]
        market = Mock()
        market.klines.return_value = rows
        with patch("toobit.b_balanced_3x.ToobitMarketData", return_value=market):
            result = _catch_up_bars(
                Mock(), start, int(start.timestamp() * 1000 + 4 * INTERVAL_MS),
                [_parse_bar(row) for row in rows],
            )
        self.assertEqual(len(result), 3)
        self.assertEqual(result[0].timestamp, start.replace(hour=1))
        self.assertEqual(result[-1].timestamp, start.replace(hour=3))

    def test_catch_up_fails_closed_on_missing_hour(self):
        from toobit.b_balanced_3x import _catch_up_bars, _parse_bar, INTERVAL_MS
        start = datetime(2026, 12, 1, 0, tzinfo=timezone.utc)
        rows = [[int(start.timestamp() * 1000 + i * INTERVAL_MS),
                 "100", "101", "99", "100", "1"] for i in (1, 3)]
        market = Mock()
        market.klines.return_value = rows
        with patch("toobit.b_balanced_3x.ToobitMarketData", return_value=market):
            with self.assertRaisesRegex(RuntimeError, "missing, duplicate, or out-of-order"):
                _catch_up_bars(
                    Mock(), start, int(start.timestamp() * 1000 + 4 * INTERVAL_MS),
                    [_parse_bar(row) for row in rows],
                )

    def test_tick_can_replay_missed_bar_without_generating_entry(self):
        runner = BBalancedRunner()
        runner.state.regime_active = True
        runner.state.current_zone = RegimeZone(1, bar(0).timestamp, zone_high=100.0)
        events = runner.tick(bar(1), allow_entries=False)
        self.assertFalse(any("ENTRY_SIGNAL" in event for event in events))
        self.assertEqual(runner.state.position_state, "flat")
        self.assertEqual(runner.last_bar_ts, bar(1).timestamp)

    def test_preview_does_not_process_the_same_closed_bar_twice(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "preview.json"
            runner = BBalancedRunner()
            runner.rsi_buffer = [100.0] * 100
            runner.last_bar_ts = bar(1).timestamp
            runner.save(state_path)
            before = BBalancedRunner.load(state_path)
            same = MarketBar(bar(1).timestamp, 100, 101, 99, 100, 1)
            with patch.dict(os.environ, {
                "TOOBIT_STRATEGY_STATE_PATH": str(state_path),
                "TOOBIT_LIVE_TRADING_ENABLED": "false",
            }), patch("toobit.b_balanced_3x._closed_bars", return_value=(1, [same])):
                result = execute(Mock(), allow_entries=False, allow_exits=False)
            after = BBalancedRunner.load(state_path)
            self.assertEqual(result["mode"], "NO_NEW_CLOSED_BAR")
            self.assertEqual(after.last_bar_ts, before.last_bar_ts)
            self.assertEqual(after.rsi_buffer, before.rsi_buffer)

    def test_preview_mode_does_not_send_orders_or_write_strategy_state(self):
        client = Mock()
        from toobit.market_data import ToobitMarketData
        market = Mock()
        market.server_time.return_value = int(datetime(2026, 12, 7, 12, tzinfo=timezone.utc).timestamp() * 1000)
        rows = []
        start = market.server_time.return_value - 100 * 3_600_000
        for i in range(100):
            ts = start + i * 3_600_000
            rows.append([ts, "100", "101", "99", "100", "1"])
        market.klines.return_value = rows
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            runner = BBalancedRunner()
            runner.warmup([
                MarketBar(datetime.fromtimestamp((start + i * 3_600_000) / 1000, timezone.utc),
                          100, 101, 99, 100, 1)
                for i in range(99)
            ])
            runner.save(state)
            exec_state = Path(tmp) / "execution.json"
            with patch.dict("os.environ", {
                "TOOBIT_STRATEGY_STATE_PATH": str(state),
                "TOOBIT_B_BALANCED_EXECUTION_STATE_PATH": str(exec_state),
                "TOOBIT_LIVE_TRADING_ENABLED": "false",
            }), patch("toobit.b_balanced_3x._closed_bars", return_value=(market.server_time.return_value, [
                MarketBar(datetime.fromtimestamp((start + i * 3_600_000) / 1000, timezone.utc),
                          100, 101, 99, 100, 1)
                for i in range(99)
            ] + [MarketBar(datetime.fromtimestamp((start + 99 * 3_600_000) / 1000, timezone.utc),
                           100, 101, 99, 100, 1)])):
                result = execute(client, allow_entries=False, allow_exits=False)
            self.assertEqual(result["mode"], "PREVIEW_ONLY")
            client.place_b_balanced_market_entry.assert_not_called()
            client.place_b_balanced_catastrophe_stop.assert_not_called()
            self.assertFalse(exec_state.exists())


if __name__ == "__main__":
    unittest.main()
