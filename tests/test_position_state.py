import tempfile
import unittest
from pathlib import Path

from toobit.position_state import (
    create_position_state, load_position_state, save_position_state, update_position_peak,
)


class PositionStateTests(unittest.TestCase):
    def test_peak_only_moves_up_and_stop_steps_follow_64_roi(self):
        state = create_position_state(
            symbol="BTC-SWAP-USDT", side="LONG", quantity_contracts="1",
            entry_price="100", opened_at_ms=1700000000000,
        )
        state = update_position_peak(state, "128")
        self.assertEqual(state["peak_roi_percent"], "128")
        self.assertEqual(state["stop_roi_percent"], "64")
        state = update_position_peak(state, "90")
        self.assertEqual(state["peak_roi_percent"], "128")
        self.assertEqual(state["stop_roi_percent"], "64")

    def test_position_state_survives_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "position.json"
            state = create_position_state(
                symbol="ETH-SWAP-USDT", side="SHORT", quantity_contracts="2",
                entry_price="2000", opened_at_ms=1700000000000,
            )
            save_position_state(path, state)
            self.assertEqual(load_position_state(path), state)

    def test_invalid_position_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "position.json"
            path.write_text('{"version":1,"symbol":"BTC","side":"BUY"}', encoding="utf-8")
            self.assertIsNone(load_position_state(path))


if __name__ == "__main__":
    unittest.main()
