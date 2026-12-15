import unittest

from toobit.strategies.registry import get_strategy_executor, list_strategies, register_strategy


class StrategyRegistryTests(unittest.TestCase):
    def test_builtin_strategy_is_loaded_by_portfolio_dispatcher(self):
        from toobit.strategies import load_builtin_strategies
        load_builtin_strategies()
        self.assertIn("supertrend_bollinger", list_strategies())
        self.assertIn("ensemble_trend_following", list_strategies())
        self.assertIn("regression_divergence", list_strategies())
        self.assertTrue(callable(get_strategy_executor("supertrend_bollinger")))

    def test_duplicate_strategy_id_fails_closed(self):
        def first(*args, **kwargs):
            return {}
        def second(*args, **kwargs):
            return {}
        register_strategy("unit_test_strategy", first)
        with self.assertRaises(ValueError):
            register_strategy("unit_test_strategy", second)

    def test_unknown_strategy_has_actionable_error(self):
        with self.assertRaisesRegex(ValueError, "unknown strategy_id"):
            get_strategy_executor("not_registered")

    def test_dual_cycle_runs_both_independently_when_first_fails(self):
        from unittest.mock import Mock, patch
        from toobit.portfolio import run_portfolio_cycle
        calls = []
        def supertrend(client, *, allow_entries, allow_exits):
            calls.append(("supertrend_bollinger", allow_entries, allow_exits))
            raise RuntimeError("isolated strategy failure")
        def ensemble(client, *, allow_entries, allow_exits):
            calls.append(("ensemble_trend_following", allow_entries, allow_exits))
            return {"mode": "ok", "opened_positions": [], "closed_positions": [],
                    "rebalanced_positions": [], "not_traded_opportunities": []}
        def executor_for(name):
            return {"supertrend_bollinger": supertrend,
                    "ensemble_trend_following": ensemble}[name]
        client = Mock()
        client.get_futures_positions.return_value = []
        with patch.dict("os.environ", {"TOOBIT_DUAL_STRATEGY_ENABLED": "true"}, clear=False), \
             patch("toobit.portfolio._shared_risk_assessment", return_value={"entries_allowed": True}), \
             patch("toobit.strategies.registry.get_strategy_executor", side_effect=executor_for):
            result = run_portfolio_cycle(client)
        self.assertEqual([x[0] for x in calls], ["supertrend_bollinger", "ensemble_trend_following"])
        self.assertEqual(len(result["strategies"]), 2)
        self.assertEqual(len(result["strategy_errors"]), 1)
        self.assertEqual(result["strategies"][1]["strategy_id"], "ensemble_trend_following")


if __name__ == "__main__":
    unittest.main()
