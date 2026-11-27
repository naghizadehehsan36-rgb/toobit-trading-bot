import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from toobit.oi_history import add_sample, load_history, percentage_change, save_history


class OpenInterestHistoryTests(unittest.TestCase):
    def test_calculates_only_when_prior_sample_is_in_window(self):
        now = 1_700_000_900_000
        history = [{"symbol": "BTC-SWAP-USDT", "timestamp_ms": now - 300_000, "size": "100"}]
        self.assertEqual(
            percentage_change(history, symbol="BTC-SWAP-USDT", current_size="103",
                              now_ms=now, window="5m"),
            Decimal("3.00"),
        )
        self.assertIsNone(
            percentage_change(history, symbol="BTC-SWAP-USDT", current_size="103",
                              now_ms=now, window="15m"),
        )

    def test_rejects_invalid_size_and_deduplicates_timestamp(self):
        now = 1_700_000_900_000
        with self.assertRaises(ValueError):
            add_sample([], symbol="BTC-SWAP-USDT", size="0", timestamp_ms=now)
        rows = add_sample([], symbol="BTC-SWAP-USDT", size="100", timestamp_ms=now)
        rows = add_sample(rows, symbol="BTC-SWAP-USDT", size="101", timestamp_ms=now)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["size"], "101")

    def test_persistence_round_trip_and_corrupt_state_warmup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "oi.json"
            rows = add_sample([], symbol="ETH-SWAP-USDT", size="12.5", timestamp_ms=1000)
            save_history(path, rows)
            self.assertEqual(load_history(path), rows)
            path.write_text("{broken", encoding="utf-8")
            self.assertEqual(load_history(path), [])

    def test_old_sample_outside_tolerance_is_not_used(self):
        now = 1_700_000_900_000
        history = [{"symbol": "BTC-SWAP-USDT", "timestamp_ms": now - 500_000, "size": "100"}]
        self.assertIsNone(
            percentage_change(history, symbol="BTC-SWAP-USDT", current_size="110",
                              now_ms=now, window="5m"),
        )


if __name__ == "__main__":
    unittest.main()
