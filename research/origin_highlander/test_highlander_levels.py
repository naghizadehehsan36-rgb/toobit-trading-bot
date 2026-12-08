import unittest
import pandas as pd
from highlander_levels import run_highlander_levels, level_state_at, BREAK, BREAK_TOUCHED

class HighlanderLevelTests(unittest.TestCase):
    def make(self, rows):
        idx = pd.date_range("2025-01-01", periods=len(rows), freq="1h", tz="UTC")
        return pd.DataFrame(rows, index=idx, columns=["open","high","low","close"])

    def test_requires_no_touch_gap_before_first_touch(self):
        # two red bars create a down level at the first red bar's high;
        # next bar does not touch it (gap 1), following bar touches it.
        df = self.make([
            [10,11,9,10.5],
            [10.5,12,9,9.5],
            [9.5,11,8,9.0],
            [9.0,10,8,9.5],
            [9.5,12,9,10.0],
        ])
        levels, events = run_highlander_levels(df, tick_size=0.01, min_range_ticks=1)
        created = [e for e in events if e.event == "level_created"]
        self.assertTrue(created)
        first = [e for e in events if e.event == "first_touch"]
        self.assertTrue(first)
        self.assertEqual(first[0].bar, 4)
        self.assertEqual(first[0].state, BREAK_TOUCHED)

    def test_future_events_are_not_visible(self):
        df = self.make([
            [10,11,9,10.5],
            [10.5,12,9,9.5],
            [9.5,11,8,9.0],
            [9.0,10,8,9.5],
            [9.5,12,9,10.0],
        ])
        levels, events = run_highlander_levels(df, tick_size=0.01, min_range_ticks=1)
        event = events[0]
        self.assertIsNone(level_state_at(events, event.level_id, event.available_time-pd.Timedelta(seconds=1)))
        self.assertIsNotNone(level_state_at(events, event.level_id, event.available_time))

if __name__ == "__main__":
    unittest.main()
