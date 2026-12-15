import math
import unittest

from toobit.regression_divergence import (
    BACKTEST_FEE_PER_SIDE, BACKTEST_SLIPPAGE_PER_SIDE,
    MAX_HOLD_CALENDAR_DAYS, calculate_indicators,
)


class RegressionDivergenceTests(unittest.TestCase):
    def test_strategy_parameters_match_research_backtest(self):
        self.assertEqual(MAX_HOLD_CALENDAR_DAYS, 15)
        self.assertAlmostEqual(BACKTEST_FEE_PER_SIDE, 0.0006)
        self.assertAlmostEqual(BACKTEST_SLIPPAGE_PER_SIDE, 0.0005)

    def test_indicator_series_has_aligned_output_and_warmup(self):
        target = [100.0 + i * 0.7 + math.sin(i / 4) for i in range(180)]
        reference = [200.0 + i * 0.4 + math.sin(i / 5) for i in range(180)]
        result = calculate_indicators(target, reference)
        self.assertEqual(len(result["raw_divergence"]), len(target))
        self.assertEqual(len(result["divergence_index"]), len(target))
        self.assertEqual(len(result["trend_correlation"]), len(target))
        self.assertTrue(math.isnan(result["divergence_index"][99]))
        self.assertTrue(math.isfinite(result["divergence_index"][-1]))

    def test_mismatched_series_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "identical lengths"):
            calculate_indicators([1.0, 2.0], [1.0])


if __name__ == "__main__":
    unittest.main()


class PendingClient:
    def __init__(self, order, positions=None):
        self.order = order
        self.positions = list(positions or [])
        self.cancelled = []

    def get_regular_order(self, *, client_order_id):
        return dict(self.order)

    def cancel_regular_order(self, *, client_order_id):
        self.cancelled.append(client_order_id)
        return {"status": "ORDER_CANCELED"}

    def get_futures_positions(self):
        return list(self.positions)


class RegressionDivergenceLifecycleTests(unittest.TestCase):
    def test_state_round_trip_and_corrupt_state_fails_closed(self):
        import tempfile
        from pathlib import Path
        from toobit import regression_divergence as rd

        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "REG_DIVERGENCE" / "state.json")
            state = rd._empty_live_state()
            state["last_processed_session_ms"] = 123456
            state["position"] = {
                "symbol": rd.SYMBOL, "side": "SHORT",
                "quantity_contracts": "0.01", "entry_price": "2000",
                "opened_at_ms": 123456, "entry_session_end_ms": 120000,
            }
            rd._save_live_state(path, state)
            self.assertEqual(rd._load_live_state(path), state)
            Path(path).write_text('{"version":99}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "cannot safely load"):
                rd._load_live_state(path)

    def test_filled_pending_order_recovers_without_resubmission(self):
        import tempfile
        from pathlib import Path
        from toobit import regression_divergence as rd

        client_id = "regdiv-0123456789abcdef01234567"
        state = rd._empty_live_state()
        state["pending_orders"][client_id] = {
            "client_order_id": client_id, "symbol": rd.SYMBOL, "side": "LONG",
            "quantity_contracts": "0.02", "created_at_ms": 1000, "session_end_ms": 900,
        }
        order = {
            "clientOrderId": client_id, "symbol": rd.SYMBOL, "side": "BUY",
            "positionSide": "LONG", "type": "LIMIT", "timeInForce": "IOC",
            "status": "FILLED", "origQty": "0.02", "executedQty": "0.02",
            "avgPrice": "2000",
        }
        client = PendingClient(order, [{
            "symbol": rd.SYMBOL, "side": "LONG", "position": "0.02", "avgPrice": "2000",
        }])
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "state.json")
            rd._save_live_state(path, state)
            recovered = rd._reconcile_pending(client, state, path)
        self.assertEqual(recovered[0]["executed_quantity"], "0.02")
        self.assertEqual(client.cancelled, [])
        self.assertEqual(state["pending_orders"], {})
        self.assertEqual(state["position"]["side"], "LONG")

    def test_zero_fill_pending_order_is_cleared_after_terminal_readback(self):
        import tempfile
        from pathlib import Path
        from toobit import regression_divergence as rd

        client_id = "regdiv-0123456789abcdef01234567"
        state = rd._empty_live_state()
        state["pending_orders"][client_id] = {
            "client_order_id": client_id, "symbol": rd.SYMBOL, "side": "SHORT",
            "quantity_contracts": "0.02", "created_at_ms": 1000, "session_end_ms": 900,
        }
        order = {
            "clientOrderId": client_id, "symbol": rd.SYMBOL, "side": "SELL",
            "positionSide": "SHORT", "type": "LIMIT", "timeInForce": "IOC",
            "status": "CANCELED", "origQty": "0.02", "executedQty": "0",
            "avgPrice": "0",
        }
        client = PendingClient(order)
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "state.json")
            rd._save_live_state(path, state)
            rd._reconcile_pending(client, state, path)
        self.assertEqual(state["pending_orders"], {})
        self.assertIsNone(state["position"])

    def test_live_entry_gate_requires_explicit_global_enable(self):
        import os
        from unittest.mock import patch
        from toobit import regression_divergence as rd

        with patch.dict(os.environ, {"TOOBIT_LIVE_TRADING_ENABLED": "false"}):
            with self.assertRaisesRegex(RuntimeError, "gate is closed"):
                rd.execute(object(), allow_entries=True, allow_exits=True)

    def test_close_clears_state_only_after_exchange_flat_confirmation(self):
        import tempfile
        from pathlib import Path
        from toobit import regression_divergence as rd

        class CloseClient:
            def __init__(self):
                self.close_args = None

            def close_position_with_ioc_and_preserve_stop(self, *args, **kwargs):
                self.close_args = (args, kwargs)
                return {"closed": True}

            def get_futures_positions(self):
                return []

        client = CloseClient()
        state = rd._empty_live_state()
        state["position"] = {
            "symbol": rd.SYMBOL, "side": "LONG", "quantity_contracts": "0.01",
            "entry_price": "2000", "opened_at_ms": 1000, "entry_session_end_ms": 900,
        }
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "state.json")
            rd._save_live_state(path, state)
            result = rd._close_owned_position(client, state, path, "test exit")
        self.assertEqual(result["exit_reason"], "test exit")
        self.assertIsNone(state["position"])
        self.assertEqual(client.close_args[0], (rd.SYMBOL, "LONG"))
        self.assertTrue(client.close_args[1]["allow_live_close"])
        self.assertFalse(client.close_args[1]["require_stop"])
        self.assertEqual(client.close_args[1]["max_slippage"], str(rd.BACKTEST_SLIPPAGE_PER_SIDE))

    def test_entry_persists_intent_before_submission_and_caps_notional_at_equity(self):
        import tempfile
        from pathlib import Path
        from decimal import Decimal
        from toobit import regression_divergence as rd

        class EntryClient:
            def __init__(self, state_path):
                self.state_path = state_path
                self.position = None
                self.submitted = None

            def get_futures_positions(self):
                return [] if self.position is None else [self.position]

            def get_futures_balance(self):
                return [{"coin": "USDT", "availableBalance": "100", "balance": "100"}]

            def get_mark_price(self, symbol):
                return Decimal("2000")

            def get_contract(self, symbol):
                return {
                    "contractMultiplier": "1", "minTradePrecision": "0.001",
                    "filters": [{"filterType": "LOT_SIZE", "minQty": "0.001", "stepSize": "0.001"}],
                }

            def place_ioc_limit_order(self, **kwargs):
                persisted = rd._load_live_state(self.state_path)
                assert len(persisted["pending_orders"]) == 1
                self.submitted = kwargs
                qty = Decimal(str(kwargs["quantity_contracts"]))
                self.position = {
                    "symbol": kwargs["symbol"], "side": kwargs["side"],
                    "position": str(qty), "avgPrice": "2000",
                }
                return {"executedQuantity": qty, "status": "FILLED"}

        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "state.json")
            state = rd._empty_live_state()
            client = EntryClient(path)
            opened = rd._open_owned_position(client, state, path, "LONG", 123456)
        self.assertEqual(opened["side"], "LONG")
        self.assertIsNone(client.submitted["planned_total_risk_usdt"])
        self.assertFalse(client.submitted["enforce_daily_loss_limit"])
        self.assertFalse(client.submitted["require_isolated_margin"])
        self.assertLessEqual(Decimal(opened["quantity"]) * Decimal("2000"), Decimal("100"))
        self.assertEqual(state["pending_orders"], {})
        self.assertEqual(state["position"]["entry_session_end_ms"], 123456)

    def test_any_unowned_account_position_blocks_entry(self):
        import tempfile
        from pathlib import Path
        from toobit import regression_divergence as rd

        class OccupiedClient:
            order_called = False

            def get_futures_positions(self):
                return [{"symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "0.001"}]

            def place_ioc_limit_order(self, **kwargs):
                self.order_called = True
                raise AssertionError("must not submit an order")

        client = OccupiedClient()
        state = rd._empty_live_state()
        with tempfile.TemporaryDirectory() as directory:
            result = rd._open_owned_position(
                client, state, str(Path(directory) / "state.json"), "LONG", 123456
            )
        self.assertIsNone(result)
        self.assertFalse(client.order_called)


class RegressionDivergenceExecutionTimingTests(unittest.TestCase):
    def test_entries_only_allowed_near_next_daily_session_open(self):
        from toobit.regression_divergence import (
            MAX_ENTRY_DELAY_MS, _entry_window_is_open,
        )
        self.assertTrue(_entry_window_is_open(0))
        self.assertTrue(_entry_window_is_open(MAX_ENTRY_DELAY_MS))
        self.assertFalse(_entry_window_is_open(MAX_ENTRY_DELAY_MS + 1))
        self.assertFalse(_entry_window_is_open(-1))
