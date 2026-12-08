import unittest
import pandas as pd
from strategy_engine import detect_engulf_setups, build_trades_1m, validate_ohlcv

def frame(rows, start, freq):
    idx = pd.date_range(start=start, periods=len(rows), freq=freq, tz="UTC")
    return pd.DataFrame(rows, index=idx, columns=["open","high","low","close","volume"])

class StrategyEngineTests(unittest.TestCase):
    def test_engulf_setup_only_available_after_hour_close(self):
        rows = [
            *([[10,11,9,10.5,100]]*13),
            [10.5,11,8,9,100],
            [9,12,8.5,11.5,100],
        ] + [[11.5,12,11,11.5,100]]*2
        h1 = frame(rows, "2025-01-01", "1h")
        setups = detect_engulf_setups(h1, "TEST-USDT")
        self.assertEqual(len(setups), 1)
        self.assertEqual(setups[0].available_time, h1.index[14] + pd.Timedelta(hours=1))

    def test_no_activation_before_setup_close(self):
        hrows = [[10,11,9,10.5,100]]*13 + [[10.5,11,8,9,100],[9,12,8.5,11.5,100]] + [[11.5,12,11,11.5,100]]*2
        h1 = frame(hrows, "2025-01-01", "1h")
        setups = detect_engulf_setups(h1, "TEST")
        setup = setups[0]
        mrows = [[setup.entry, setup.entry+0.1, setup.entry-0.1, setup.entry, 1]]*10
        m1 = frame(mrows, setup.engulf_open_time, "1min")
        # All touches in the engulf hour are ignored; there is no later touch.
        self.assertEqual(build_trades_1m(h1, m1, "TEST"), [])

    def test_invalid_naive_timestamp_rejected(self):
        df = pd.DataFrame([[1,2,0,1,1]], columns=["open","high","low","close","volume"],
                          index=pd.date_range("2025-01-01", periods=1, freq="1h"))
        with self.assertRaises(ValueError):
            validate_ohlcv(df)

if __name__ == "__main__":
    unittest.main()
