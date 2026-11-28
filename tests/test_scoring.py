import unittest
from decimal import Decimal

from toobit.scoring import calculate_score, linear_score, rank_candidates


class ScoringTests(unittest.TestCase):
    def test_linear_score_clamps_and_interpolates(self):
        self.assertEqual(linear_score("1", "1", "3"), Decimal("0"))
        self.assertEqual(linear_score("2", "1", "3"), Decimal("50"))
        self.assertEqual(linear_score("4", "1", "3"), Decimal("100"))

    def test_strategy_weights_produce_expected_score(self):
        result = calculate_score(
            move_5m_pct="2", min_move_5m_pct="1",
            move_15m_pct="3", min_move_15m_pct="1.5",
            volume_ratio="3", trend_1h_pct="0.9",
        )
        self.assertEqual(result.r5, Decimal("50"))
        self.assertEqual(result.r15, Decimal("50"))
        self.assertEqual(result.volume, Decimal("50"))
        self.assertEqual(result.trend, Decimal("50"))
        self.assertEqual(result.total, Decimal("50.00"))

    def test_maximum_score_is_one_hundred(self):
        result = calculate_score(
            move_5m_pct="3", min_move_5m_pct="1",
            move_15m_pct="4.5", min_move_15m_pct="1.5",
            volume_ratio="4.5", trend_1h_pct="1.5",
        )
        self.assertEqual(result.total, Decimal("100.00"))

    def test_rank_filters_below_65_and_limits_to_ten(self):
        rows = [{"symbol": f"COIN{i}", "score": str(80 + i)} for i in range(12)]
        rows += [{"symbol": "LOW", "score": "64.99"}]
        ranked = rank_candidates(rows, limit=10, minimum_score="65")
        self.assertEqual(len(ranked), 10)
        self.assertEqual(ranked[0]["symbol"], "COIN11")
        self.assertNotIn("LOW", [row["symbol"] for row in ranked])

    def test_invalid_bounds_fail_closed(self):
        with self.assertRaises(ValueError):
            linear_score("2", "2", "2")
        with self.assertRaises(ValueError):
            calculate_score(
                move_5m_pct="1", min_move_5m_pct="0",
                move_15m_pct="1", min_move_15m_pct="1",
                volume_ratio="2", trend_1h_pct="1",
            )


if __name__ == "__main__":
    unittest.main()
