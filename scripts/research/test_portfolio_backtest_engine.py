import csv
import tempfile
import unittest
from datetime import date
from pathlib import Path

from portfolio_backtest_engine import curve_metrics, run


class PortfolioEngineTests(unittest.TestCase):
    def test_metrics_compound_and_drawdown(self):
        m = curve_metrics([0.10, -0.10, 0.05], [date(2025,1,1), date(2025,1,2), date(2025,1,3)])
        self.assertAlmostEqual(m["ending_equity_from_1"], 1.0395)
        self.assertGreater(m["max_drawdown"], 0)

    def test_four_strategy_equal_weight_portfolio(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (root / "strategy_daily_returns.csv").open("w", newline="") as f:
                w = csv.writer(f); w.writerow(["date","strategy","net_return"])
                for s in ("ST_BB","DONCHIAN","B_BALANCED","REG_DIVERGENCE"):
                    w.writerow(["2025-01-01",s,0.04])
                    w.writerow(["2025-01-02",s,-0.02])
            with (root / "strategy_trades.csv").open("w", newline="") as f:
                w = csv.writer(f); w.writerow(["strategy","net_return"])
                for s in ("ST_BB","DONCHIAN","B_BALANCED","REG_DIVERGENCE"):
                    w.writerow([s,0.1]); w.writerow([s,-0.05])
            result = run(root, root / "out.json")
            self.assertAlmostEqual(result["portfolio"]["cumulative_return"], 0.0192)
            self.assertAlmostEqual(result["strategies"]["ST_BB"]["trade_profit_factor"], 2.0)
            self.assertEqual(result["capital_allocation"]["REG_DIVERGENCE"], 0.25)

    def test_requires_common_date_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (root / "strategy_daily_returns.csv").open("w", newline="") as f:
                w = csv.writer(f); w.writerow(["date","strategy","net_return"])
                for s in ("ST_BB","DONCHIAN","B_BALANCED","REG_DIVERGENCE"):
                    w.writerow(["2025-01-01",s,0.0])
                w.writerow(["2025-01-02","ST_BB",0.0])
            with (root / "strategy_trades.csv").open("w", newline="") as f:
                w = csv.writer(f); w.writerow(["strategy","net_return"])
            with self.assertRaises(ValueError):
                run(root, root / "out.json")


if __name__ == "__main__":
    unittest.main()
