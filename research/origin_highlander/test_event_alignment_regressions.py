"""Regression cases for event-time feature availability."""
import unittest
from datetime import timedelta
from time_alignment import last_closed_bar_index, utc_datetime

class EventAlignmentRegressionTests(unittest.TestCase):
    def test_activation_inside_hour_cannot_read_that_hour_final_values(self):
        opens = [utc_datetime("2026-03-01T08:00:00Z"), utc_datetime("2026-03-01T09:00:00Z"), utc_datetime("2026-03-01T10:00:00Z")]
        self.assertEqual(last_closed_bar_index(opens, timedelta(hours=1), utc_datetime("2026-03-01T09:37:00Z")), 0)

    def test_engulf_features_available_only_at_engulf_close(self):
        opens = [utc_datetime("2026-03-01T08:00:00Z"), utc_datetime("2026-03-01T09:00:00Z")]
        self.assertEqual(last_closed_bar_index(opens, timedelta(hours=1), utc_datetime("2026-03-01T09:59:00Z")), 0)
        self.assertEqual(last_closed_bar_index(opens, timedelta(hours=1), utc_datetime("2026-03-01T10:00:00Z")), 1)

    def test_4h_regime_does_not_leak_into_intrabar_event(self):
        opens = [utc_datetime("2026-03-01T00:00:00Z"), utc_datetime("2026-03-01T04:00:00Z")]
        self.assertEqual(last_closed_bar_index(opens, timedelta(hours=4), utc_datetime("2026-03-01T06:15:00Z")), 0)
        self.assertEqual(last_closed_bar_index(opens, timedelta(hours=4), utc_datetime("2026-03-01T08:00:00Z")), 1)

    def test_no_future_bar_fallback(self):
        opens = [utc_datetime("2026-03-01T10:00:00Z")]
        self.assertIsNone(last_closed_bar_index(opens, timedelta(hours=1), utc_datetime("2026-03-01T10:30:00Z")))

if __name__ == "__main__":
    unittest.main()
