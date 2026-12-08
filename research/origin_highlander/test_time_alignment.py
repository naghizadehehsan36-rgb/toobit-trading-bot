"""Synthetic tests: no network access and no production imports."""
import unittest
from datetime import timedelta

from time_alignment import last_closed_bar_index, utc_datetime


class ClosedBarAlignmentTests(unittest.TestCase):
    def setUp(self):
        self.opens_4h = [
            utc_datetime("2026-01-01T20:00:00Z"),
            utc_datetime("2026-01-02T00:00:00Z"),
            utc_datetime("2026-01-02T04:00:00Z"),
        ]

    def test_before_first_bar_close_returns_none(self):
        self.assertIsNone(last_closed_bar_index(
            self.opens_4h, timedelta(hours=4),
            utc_datetime("2026-01-01T23:59:00Z"),
        ))

    def test_inside_four_hour_bar_uses_previous_closed_bar(self):
        self.assertEqual(last_closed_bar_index(
            self.opens_4h, timedelta(hours=4),
            utc_datetime("2026-01-02T01:59:00Z"),
        ), 0)

    def test_exact_four_hour_close_is_available(self):
        self.assertEqual(last_closed_bar_index(
            self.opens_4h, timedelta(hours=4),
            utc_datetime("2026-01-02T04:00:00Z"),
        ), 1)

    def test_one_minute_before_next_close_does_not_see_it(self):
        self.assertEqual(last_closed_bar_index(
            self.opens_4h, timedelta(hours=4),
            utc_datetime("2026-01-02T07:59:00Z"),
        ), 1)

    def test_next_four_hour_close_is_available(self):
        self.assertEqual(last_closed_bar_index(
            self.opens_4h, timedelta(hours=4),
            utc_datetime("2026-01-02T08:00:00Z"),
        ), 2)

    def test_naive_event_time_is_rejected(self):
        from datetime import datetime
        with self.assertRaises(ValueError):
            last_closed_bar_index(self.opens_4h, timedelta(hours=4),
                                  datetime(2026, 1, 2, 4, 0))

    def test_unsorted_source_bars_are_rejected(self):
        with self.assertRaises(ValueError):
            last_closed_bar_index(list(reversed(self.opens_4h)),
                                  timedelta(hours=4),
                                  utc_datetime("2026-01-02T08:00:00Z"))


if __name__ == "__main__":
    unittest.main()
