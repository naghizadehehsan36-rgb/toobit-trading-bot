import unittest
from decimal import Decimal

from toobit.execution_guard import calculate_cost_budget, estimate_market_execution


class ExecutionGuardTests(unittest.TestCase):
    def test_long_sweeps_asks_and_checks_depth_and_slippage(self):
        result = estimate_market_execution(
            side="LONG", contracts="1", contract_multiplier="1",
            bids=[["99.9", "100"]], asks=[["100", "2"], ["100.1", "10"]],
        )
        self.assertEqual(result.side, "LONG")
        self.assertEqual(result.base_quantity, Decimal("1"))
        self.assertEqual(result.vwap_price, Decimal("100"))
        self.assertGreaterEqual(result.depth_multiple, Decimal("3"))

    def test_short_sweeps_bids(self):
        result = estimate_market_execution(
            side="SHORT", contracts="1", contract_multiplier="1",
            bids=[["100", "2"], ["99.9", "10"]], asks=[["100.1", "100"]],
        )
        self.assertEqual(result.vwap_price, Decimal("100"))

    def test_rejects_insufficient_depth(self):
        with self.assertRaises(ValueError):
            estimate_market_execution(
                side="LONG", contracts="1", contract_multiplier="1",
                bids=[["99", "1"]], asks=[["100", "1"]],
            )

    def test_rejects_slippage_over_030_percent(self):
        with self.assertRaises(ValueError):
            estimate_market_execution(
                side="LONG", contracts="1", contract_multiplier="1",
                bids=[["99.9", "100"]],
                asks=[["100", "0.5"], ["100.4", "10"]],
            )

    def test_cost_budget_includes_two_fees_two_slippage_legs_and_funding(self):
        budget = calculate_cost_budget(
            risk_budget_usdt="0.25", position_notional_usdt="10", leverage="20",
            entry_fee_rate="0.0005", exit_fee_rate="0.0005",
            slippage_rate_per_leg="0.003", funding_rate_per_period="0.0001",
            funding_periods_reserved=3,
        )
        self.assertGreater(budget.total_reserved_costs_usdt, 0)
        self.assertLessEqual(
            budget.price_loss_budget_usdt + budget.total_reserved_costs_usdt,
            Decimal("0.25"),
        )

    def test_cost_budget_fails_closed_when_total_exceeds_risk(self):
        with self.assertRaises(ValueError):
            calculate_cost_budget(
                risk_budget_usdt="0.01", position_notional_usdt="10", leverage="2",
                entry_fee_rate="0.01", exit_fee_rate="0.01",
                slippage_rate_per_leg="0.003", funding_rate_per_period="0.001",
                funding_periods_reserved=5,
            )


if __name__ == "__main__":
    unittest.main()
