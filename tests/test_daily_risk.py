import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from toobit.daily_risk import (
    daily_loss_limit_hit, daily_net_pnl, load_daily_state,
    new_daily_state, save_daily_state, update_daily_snapshot, utc_day_key,
)


class DailyRiskTests(unittest.TestCase):
    def test_utc_day_key_and_midnight_rollover(self):
        before = 1_700_000_000_000
        self.assertTrue(utc_day_key(before).startswith("2023-"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "daily.json"
            state = new_daily_state(utc_day_key(before))
            save_daily_state(path, state)
            next_day = before + 86_400_000
            self.assertNotEqual(load_daily_state(path, timestamp_ms=next_day)["utc_day"], state["utc_day"])

    def test_daily_loss_includes_realized_unrealized_fees_and_funding(self):
        state = update_daily_snapshot(
            new_daily_state("2026-11-28"), realized_pnl_usdt="-0.7",
            unrealized_pnl_usdt="-0.3", fees_usdt="0.1", funding_paid_usdt="0.05",
        )
        self.assertEqual(daily_net_pnl(state), Decimal("-1.15"))
        self.assertFalse(daily_loss_limit_hit(state))
        state = update_daily_snapshot(
            state, realized_pnl_usdt="-0.8", unrealized_pnl_usdt="-0.3",
            fees_usdt="0.1", funding_paid_usdt="0.05",
        )
        self.assertTrue(daily_loss_limit_hit(state))

    def test_negative_funding_paid_means_funding_received(self):
        state = update_daily_snapshot(
            new_daily_state("2026-11-28"), realized_pnl_usdt="0",
            unrealized_pnl_usdt="0", fees_usdt="0", funding_paid_usdt="-0.2",
        )
        self.assertEqual(daily_net_pnl(state), Decimal("0.2"))


if __name__ == "__main__":
    unittest.main()
