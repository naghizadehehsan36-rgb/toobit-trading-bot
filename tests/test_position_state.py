import json
import tempfile
import unittest
from pathlib import Path

from toobit.position_state import (
    create_position_state, load_position_state, load_position_states,
    remove_position_state, save_position_state, update_position_peak,
)


class PositionStateTests(unittest.TestCase):
    def test_stop_uses_current_roi_and_never_moves_backwards(self):
        state = create_position_state(
            symbol="BTC-SWAP-USDT", side="LONG", quantity_contracts="1",
            entry_price="100", opened_at_ms=1700000000000,
        )
        state = update_position_peak(state, "128")
        self.assertEqual(state["peak_roi_percent"], "128")
        self.assertEqual(state["stop_roi_percent"], "64")

        # A lower current ROI may imply a lower target, but cannot loosen the stop.
        state = update_position_peak(state, "50")
        self.assertEqual(state["peak_roi_percent"], "128")
        self.assertEqual(state["stop_roi_percent"], "64")

    def test_missed_roi_milestone_is_not_applied_from_historical_peak(self):
        state = create_position_state(
            symbol="BTC-SWAP-USDT", side="LONG", quantity_contracts="1",
            entry_price="100", opened_at_ms=1700000000000,
            initial_peak_roi_percent="200",
        )
        state = update_position_peak(state, "50")
        self.assertEqual(state["peak_roi_percent"], "200")
        self.assertEqual(state["stop_roi_percent"], "-32")
        state = update_position_peak(state, "70")
        self.assertEqual(state["peak_roi_percent"], "200")
        self.assertEqual(state["stop_roi_percent"], "0")

    def test_position_state_survives_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "position.json"
            state = create_position_state(
                symbol="ETH-SWAP-USDT", side="SHORT", quantity_contracts="2",
                entry_price="2000", opened_at_ms=1700000000000,
            )
            save_position_state(path, state)
            self.assertEqual(load_position_state(path), state)

    def test_upsert_preserves_two_independent_positions_and_remove_is_scoped(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "position.json"
            btc = create_position_state(
                symbol="BTC-SWAP-USDT", side="LONG", quantity_contracts="1",
                entry_price="100", opened_at_ms=1700000000000,
            )
            eth = create_position_state(
                symbol="ETH-SWAP-USDT", side="SHORT", quantity_contracts="2",
                entry_price="2000", opened_at_ms=1700000001000,
            )
            save_position_state(path, btc)
            save_position_state(path, eth)
            states = load_position_states(path)
            self.assertEqual(len(states), 2)
            self.assertIsNone(load_position_state(path))
            remove_position_state(path, "BTC-SWAP-USDT", "LONG")
            states = load_position_states(path)
            self.assertEqual(list(states), ["ETH-SWAP-USDT|SHORT"])

    def test_legacy_single_position_state_migrates_on_next_save(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "position.json"
            legacy = {
                "version": 1, "symbol": "BTC-SWAP-USDT", "side": "LONG",
                "quantity_contracts": "1", "entry_price": "100",
                "opened_at_ms": 1700000000000, "peak_roi_percent": "0",
                "stop_roi_percent": "-32",
            }
            path.write_text(json.dumps(legacy), encoding="utf-8")
            states = load_position_states(path)
            self.assertEqual(len(states), 1)
            self.assertEqual(next(iter(states.values()))["version"], 2)
            eth = create_position_state(
                symbol="ETH-SWAP-USDT", side="LONG", quantity_contracts="1",
                entry_price="2000", opened_at_ms=1700000001000,
            )
            save_position_state(path, eth)
            self.assertEqual(len(load_position_states(path)), 2)

    def test_invalid_position_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "position.json"
            path.write_text('{"version":1,"symbol":"BTC","side":"BUY"}', encoding="utf-8")
            self.assertIsNone(load_position_state(path))


if __name__ == "__main__":
    unittest.main()
