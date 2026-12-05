import unittest
from decimal import Decimal

from toobit.leverage import tiers_from_risk_limits, select_max_leverage
from toobit.sizing import (calculate_position_plan, calculate_cost_aware_position_plan, calculate_structure_position_plan, contract_quantity_rules)


class PositionSizingTests(unittest.TestCase):
    def setUp(self):
        self.raw = [
            {"level": 1, "quantity": "100", "maxLeverage": 50},
            {"level": 2, "quantity": "500", "maxLeverage": 20},
            {"level": 3, "quantity": "1000", "maxLeverage": 10},
        ]
        self.tiers = tiers_from_risk_limits(self.raw, "0.01", "100")

    def test_risk_tier_quantity_converts_to_quote_notional(self):
        self.assertEqual(self.tiers[0].max_notional, Decimal("100"))
        self.assertEqual(self.tiers[1].max_notional, Decimal("500"))

    def test_current_value_schema_is_already_quote_notional(self):
        value_tiers = tiers_from_risk_limits([
            {"level": 1, "value": "10000.0", "maxLeverage": 10,
             "initialMargin": "0.1", "maintainMargin": "0.05"},
            {"level": 2, "value": "25000.0", "maxLeverage": 5,
             "initialMargin": "0.2", "maintainMargin": "0.1"},
        ], "0.01", "2.5")
        self.assertEqual(value_tiers[0].max_notional, Decimal("10000.0"))
        self.assertIsNone(value_tiers[1].max_notional)
        self.assertEqual(select_max_leverage("EVAA-SWAP-USDT", "9000", value_tiers), 10)
        self.assertEqual(select_max_leverage("EVAA-SWAP-USDT", "15000", value_tiers), 5)

    def test_ambiguous_or_mixed_tier_boundary_schema_fails_closed(self):
        with self.assertRaises(ValueError):
            tiers_from_risk_limits([
                {"level": 1, "quantity": "100", "value": "100", "maxLeverage": 10},
            ], "0.01", "100")
        with self.assertRaises(ValueError):
            tiers_from_risk_limits([
                {"level": 1, "quantity": "100", "maxLeverage": 10},
                {"level": 2, "value": "500", "maxLeverage": 5},
            ], "0.01", "100")


    def test_size_uses_minimum_quantity_and_highest_allowed_leverage(self):
        plan = calculate_position_plan(
            symbol="TEST-SWAP-USDT", risk_budget_usdt="10",
            available_margin_usdt="100", max_margin_fraction="0.5",
            entry_price="100", contract_multiplier="0.01", quantity_step="1",
            minimum_quantity="1", leverage_tiers=self.tiers,
        )
        self.assertEqual(plan.quantity_contracts, Decimal("1"))
        self.assertEqual(plan.leverage, 30)
        self.assertLessEqual(plan.planned_stop_loss_usdt, Decimal("10"))

    def test_minimum_quantity_is_rounded_up_to_step(self):
        plan = calculate_position_plan(
            symbol="TEST-SWAP-USDT", risk_budget_usdt="10",
            available_margin_usdt="100", max_margin_fraction="0.5",
            entry_price="100", contract_multiplier="0.01", quantity_step="0.5",
            minimum_quantity="1.1", leverage_tiers=self.tiers,
        )
        self.assertEqual(plan.quantity_contracts, Decimal("1.5"))

    def test_plan_uses_10x_when_that_is_the_tier_maximum(self):
        ten_x_tiers = tiers_from_risk_limits([
            {"level": 1, "quantity": "100", "maxLeverage": 10},
        ], "0.01", "100")
        plan = calculate_position_plan(
            symbol="TEN-SWAP-USDT", risk_budget_usdt="10",
            available_margin_usdt="100", max_margin_fraction="0.5",
            entry_price="100", contract_multiplier="0.01", quantity_step="1",
            minimum_quantity="1", leverage_tiers=ten_x_tiers,
        )
        self.assertEqual(plan.leverage, 10)

    def test_plan_rejects_tier_that_only_allows_less_than_10x(self):
        five_x_tiers = tiers_from_risk_limits([
            {"level": 1, "quantity": "100", "maxLeverage": 5},
        ], "0.01", "100")
        with self.assertRaisesRegex(ValueError, "below the bot minimum of 10x"):
            calculate_position_plan(
                symbol="FIVE-SWAP-USDT", risk_budget_usdt="10",
                available_margin_usdt="100", max_margin_fraction="0.5",
                entry_price="100", contract_multiplier="0.01", quantity_step="1",
                minimum_quantity="1", leverage_tiers=five_x_tiers,
            )

    def test_contract_quantity_rules_use_lot_size_and_precision(self):
        contract = {
            "contractMultiplier": "0.01", "minTradePrecision": "0.1",
            "filters": [{"filterType": "LOT_SIZE", "minQty": "0.001", "stepSize": "0.001"}],
        }
        minimum, step = contract_quantity_rules(contract)
        self.assertEqual(minimum, Decimal("0.1"))
        self.assertEqual(step, Decimal("0.1"))

    def test_cost_aware_plan_keeps_minimum_size_and_reserves_inside_total_risk(self):
        plan = calculate_cost_aware_position_plan(
            symbol="TEST-SWAP-USDT", risk_budget_usdt="0.25",
            available_margin_usdt="100", max_margin_fraction="0.5",
            entry_price="100", contract_multiplier="0.01", quantity_step="1",
            minimum_quantity="1", leverage_tiers=self.tiers,
            entry_fee_rate="0.0005", exit_fee_rate="0.0005",
            slippage_rate_per_leg="0.003", funding_rate_per_period="0.0001",
            funding_periods_reserved=3,
        )
        self.assertEqual(plan.position.quantity_contracts, Decimal("1"))
        self.assertEqual(plan.position.leverage, 30)
        self.assertLessEqual(plan.total_planned_risk_usdt, Decimal("0.25"))
        self.assertGreater(plan.costs.total_reserved_costs_usdt, 0)

    def test_absolute_margin_cap_rejects_exchange_minimum_above_two_usdt(self):
        with self.assertRaisesRegex(ValueError, "per-position margin cap"):
            calculate_position_plan(
                symbol="TEST-SWAP-USDT", risk_budget_usdt="10",
                available_margin_usdt="100", max_margin_fraction="0.5",
                max_position_margin_usdt="2", max_stop_loss_usdt="1",
                entry_price="300", contract_multiplier="1", quantity_step="1",
                minimum_quantity="1", leverage_tiers=self.tiers,
            )

    def test_cost_aware_plan_obeys_two_usdt_margin_and_064_stop_cap(self):
        plan = calculate_cost_aware_position_plan(
            symbol="TEST-SWAP-USDT", risk_budget_usdt="1.00",
            available_margin_usdt="100", max_margin_fraction="0.5",
            target_margin_usdt="2", max_position_margin_usdt="2", max_stop_loss_usdt="0.64",
            entry_price="100", contract_multiplier="0.01", quantity_step="1",
            minimum_quantity="1", leverage_tiers=self.tiers,
            entry_fee_rate="0.0005", exit_fee_rate="0.0005",
            slippage_rate_per_leg="0.003", funding_rate_per_period="0.0001",
            funding_periods_reserved=3,
        )
        self.assertLessEqual(plan.position.margin_usdt, Decimal("2"))
        self.assertGreater(plan.position.margin_usdt, Decimal("1.3"))
        self.assertLessEqual(plan.position.planned_stop_loss_usdt, Decimal("0.64"))
        self.assertLessEqual(plan.total_planned_risk_usdt, Decimal("1.00"))

    def test_minimum_quantity_that_exceeds_risk_is_rejected(self):
        with self.assertRaises(ValueError):
            calculate_position_plan(
                symbol="TEST", risk_budget_usdt="0.00001",
                available_margin_usdt="100", max_margin_fraction="0.5",
                entry_price="100", contract_multiplier="0.01",
                quantity_step="1", minimum_quantity="1", leverage_tiers=self.tiers,
            )

    def test_invalid_margin_fraction_fails_closed(self):
        with self.assertRaises(ValueError):
            calculate_position_plan(
                symbol="TEST", risk_budget_usdt="10", available_margin_usdt="100",
                max_margin_fraction="1.2", entry_price="100", contract_multiplier="1",
                quantity_step="1", minimum_quantity="1", leverage_tiers=self.tiers,
            )

    def test_risk_limit_tiers_must_increase(self):
        with self.assertRaises(ValueError):
            tiers_from_risk_limits([
                {"quantity": "100", "maxLeverage": 50},
                {"quantity": "90", "maxLeverage": 20},
            ], "0.01", "100")

    def test_structure_plan_sizes_from_stop_distance_and_caps_leverage_for_liquidation_buffer(self):
        plan = calculate_structure_position_plan(
            symbol="TEST-SWAP-USDT", risk_budget_usdt="2",
            available_margin_usdt="100", max_margin_fraction="0.5",
            target_margin_usdt="2", max_position_margin_usdt="2",
            entry_price="100", stop_price="99",
            contract_multiplier="0.01", quantity_step="1", minimum_quantity="1",
            leverage_tiers=self.tiers, entry_fee_rate="0.0005",
            exit_fee_rate="0.0005", slippage_rate_per_leg="0.003",
            funding_rate_per_period="0.0001", funding_periods_reserved=3,
        )
        self.assertEqual(plan.position.leverage, 50)
        self.assertLessEqual(plan.position.margin_usdt, Decimal("2"))
        self.assertLessEqual(plan.total_planned_risk_usdt, Decimal("2"))
        self.assertEqual(plan.position.stop_roi_percent, Decimal("-50.00"))


if __name__ == "__main__":
    unittest.main()
