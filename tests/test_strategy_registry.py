import unittest

from toobit.strategies.registry import get_strategy_executor, list_strategies, register_strategy


class StrategyRegistryTests(unittest.TestCase):
    def test_builtin_strategy_is_loaded_by_portfolio_dispatcher(self):
        from toobit.strategies import load_builtin_strategies
        load_builtin_strategies()
        self.assertIn("supertrend_bollinger", list_strategies())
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


if __name__ == "__main__":
    unittest.main()
