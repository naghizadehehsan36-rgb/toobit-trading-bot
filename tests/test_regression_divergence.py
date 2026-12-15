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
