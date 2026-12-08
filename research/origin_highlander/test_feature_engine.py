import unittest
import pandas as pd
import numpy as np

from feature_engine import (
    ALL_FEATURES, CATEGORICAL_FEATURES, NUMERIC_FEATURES,
    build_feature_row, _four_hour_bars,
)


def make_ohlcv(start, periods, freq="1h", base=100.0):
    idx = pd.date_range(start, periods=periods, freq=freq, tz="UTC")
    close = base + np.arange(periods, dtype=float) * 0.1
    op = close - 0.03
    return pd.DataFrame({
        "open": op, "high": close + 0.2, "low": op - 0.2,
        "close": close, "volume": 1000.0 + np.arange(periods),
    }, index=idx)


class FeatureEngineTests(unittest.TestCase):
    def test_schema_has_five_categorical_and_49_numeric_fields(self):
        self.assertEqual(len(CATEGORICAL_FEATURES), 5)
        self.assertEqual(len(NUMERIC_FEATURES), 49)
        self.assertEqual(len(ALL_FEATURES), 54)
        self.assertEqual(len(set(ALL_FEATURES)), 54)

    def test_four_hour_aggregation_rejects_partial_and_future_bars(self):
        h1 = make_ohlcv("2025-01-01", 12)
        # 07:30 means the 04:00-07:00 group is not fully closed.
        partial = _four_hour_bars(h1, pd.Timestamp("2025-01-01 07:30", tz="UTC"))
        self.assertEqual(list(partial.index), [pd.Timestamp("2025-01-01 00:00", tz="UTC")])
        # 08:00 closes the second group; a 09:00 H1 bar must not leak in.
        closed = _four_hour_bars(h1, pd.Timestamp("2025-01-01 08:00", tz="UTC"))
        self.assertEqual(len(closed), 2)
        self.assertEqual(closed.index[-1], pd.Timestamp("2025-01-01 04:00", tz="UTC"))

    def test_feature_row_is_finite_and_exactly_54_columns(self):
        h1 = make_ohlcv("2025-01-01", 120)
        btc = make_ohlcv("2025-01-01", 120, base=50000)
        event = pd.Timestamp("2025-01-05 12:30", tz="UTC")
        row = build_feature_row(
            h1, btc, event, "LONG", entry=111.0, origin=109.0,
            stop=108.0, engulf_open_time=pd.Timestamp("2025-01-02 04:00", tz="UTC"),
            tick_size=0.01,
        )
        self.assertEqual(set(row), set(ALL_FEATURES))
        self.assertEqual(len(row), 54)
        self.assertTrue(all(np.isfinite(float(row[k])) for k in NUMERIC_FEATURES))

    def test_future_mutations_do_not_change_features(self):
        h1 = make_ohlcv("2025-01-01", 120)
        btc = make_ohlcv("2025-01-01", 120, base=50000)
        event = pd.Timestamp("2025-01-05 12:30", tz="UTC")
        args = dict(
            activation_time=event, direction="SHORT", entry=110.0, origin=112.0,
            stop=113.0, engulf_open_time=pd.Timestamp("2025-01-02 04:00", tz="UTC"),
            tick_size=0.01,
        )
        before = build_feature_row(h1, btc, **args)
        h1_future = h1.copy()
        btc_future = btc.copy()
        h1_future.loc[h1_future.index >= pd.Timestamp("2025-01-05 13:00", tz="UTC"), ["open","high","low","close","volume"]] *= 7
        btc_future.loc[btc_future.index >= pd.Timestamp("2025-01-05 13:00", tz="UTC"), ["open","high","low","close","volume"]] *= 9
        after = build_feature_row(h1_future, btc_future, **args)
        self.assertEqual(before, after)

    def test_rejects_unclosed_engulf_bar(self):
        h1 = make_ohlcv("2025-01-01", 48)
        btc = make_ohlcv("2025-01-01", 48, base=50000)
        with self.assertRaises(ValueError):
            build_feature_row(
                h1, btc, pd.Timestamp("2025-01-01 04:30", tz="UTC"),
                "LONG", 101, 100, 99,
                pd.Timestamp("2025-01-01 04:00", tz="UTC"), 0.01,
            )


if __name__ == "__main__":
    unittest.main()
