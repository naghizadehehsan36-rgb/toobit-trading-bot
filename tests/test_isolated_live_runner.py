from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "run_isolated_strategy_live.py"
SPEC = importlib.util.spec_from_file_location("isolated_live_runner", SCRIPT)
assert SPEC and SPEC.loader
live_runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(live_runner)


class IsolatedLiveRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def configure_environment(
        self, account="ST_BB", strategy="supertrend_bollinger", live="false"
    ):
        os.environ.update({
            "TOOBIT_ACCOUNT_LABEL": account,
            "TOOBIT_STRATEGY_ID": strategy,
            "TOOBIT_API_KEY": "not-a-real-key",
            "TOOBIT_API_SECRET": "not-a-real-secret",
            "TOOBIT_ACCOUNT_STATE_DIR": str(self.root / account),
            "TOOBIT_LIVE_REPORT_PATH": str(self.root / "reports" / f"{account}.json"),
            "TOOBIT_LIVE_TRADING_ENABLED": live,
        })

    def client_for(self, user_id):
        client = Mock()
        client._request.return_value = {"code": 200, "data": {"userId": user_id}}
        return client

    def test_closed_gate_verifies_identity_without_running_strategy(self):
        self.configure_environment()
        client = self.client_for("298058271")
        with patch.object(live_runner, "ToobitFuturesClient", return_value=client), \
             patch.object(live_runner, "_notify", return_value={"status": "sent"}):
            self.assertEqual(live_runner.main(), 0)
        state_dir = self.root / "ST_BB"
        manifest = json.loads((state_dir / "ownership.json").read_text())
        self.assertEqual(manifest, {
            "version": 1,
            "account": "ST_BB",
            "user_id": "298058271",
            "strategy_id": "supertrend_bollinger",
        })
        self.assertFalse((state_dir / "supertrend_bollinger.json").exists())
        report = json.loads((self.root / "reports" / "ST_BB.json").read_text())
        self.assertEqual(report["mode"], "LIVE_GATE_CLOSED")
        self.assertIs(report["live_orders_allowed"], False)

    def test_wrong_exchange_identity_fails_closed(self):
        self.configure_environment()
        client = self.client_for("129879917")
        with patch.object(live_runner, "ToobitFuturesClient", return_value=client):
            with self.assertRaisesRegex(SystemExit, "identity mismatch"):
                live_runner.main()
        self.assertFalse((self.root / "ST_BB" / "ownership.json").exists())

    def test_state_manifest_mismatch_fails_closed(self):
        self.configure_environment()
        state_dir = self.root / "ST_BB"
        state_dir.mkdir()
        (state_dir / "ownership.json").write_text(json.dumps({
            "version": 1,
            "account": "DONCHIAN",
            "user_id": "129879917",
            "strategy_id": "ensemble_trend_following",
        }))
        client = self.client_for("298058271")
        with patch.object(live_runner, "ToobitFuturesClient", return_value=client):
            with self.assertRaisesRegex(SystemExit, "manifest mismatch"):
                live_runner.main()

    def test_live_dispatches_only_the_mapped_strategy(self):
        self.configure_environment(
            account="DONCHIAN", strategy="ensemble_trend_following", live="true"
        )
        client = self.client_for("129879917")
        executor = Mock(return_value={
            "mode": "ENSEMBLE_PORTFOLIO_RECONCILED",
            "entry_orders_sent": 0,
            "opened_positions": [],
            "closed_positions": [],
            "not_traded_opportunities": [],
        })
        import toobit.strategies as strategies_package
        import toobit.strategies.registry as registry_module

        with patch.object(live_runner, "ToobitFuturesClient", return_value=client), \
             patch.object(live_runner, "_notify", return_value={"status": "sent"}), \
             patch.object(strategies_package, "load_builtin_strategies") as load_builtin, \
             patch.object(
                 registry_module, "list_strategies",
                 return_value=("ensemble_trend_following",)
             ), \
             patch.object(
                 registry_module, "get_strategy_executor", return_value=executor
             ):
            self.assertEqual(live_runner.main(), 0)

        load_builtin.assert_called_once()
        executor.assert_called_once_with(client, allow_entries=True, allow_exits=True)
        self.assertFalse(
            (self.root / "DONCHIAN" / "ensemble_trend_following.json").exists()
        )
        report = json.loads(
            (self.root / "reports" / "DONCHIAN.json").read_text()
        )
        self.assertIs(report["completed"], True)
        self.assertEqual(os.environ["TOOBIT_AUTO_ENTRY_ENABLED"], "true")

    def test_strategy_level_halt_fails_the_workflow_instead_of_reporting_success(self):
        self.configure_environment(
            account="ST_BB", strategy="supertrend_bollinger", live="true"
        )
        client = self.client_for("298058271")
        executor = Mock(return_value={
            "mode": "STRATEGY_EXECUTION_HALTED",
            "fatal_error": "ambiguous exchange execution outcome",
            "entry_orders_sent": 0, "opened_positions": [], "closed_positions": [],
        })
        import toobit.strategies as strategies_package
        import toobit.strategies.registry as registry_module

        with (
            patch.object(live_runner, "ToobitFuturesClient", return_value=client),
            patch.object(live_runner, "_notify", return_value={"status": "sent"}),
            patch.object(strategies_package, "load_builtin_strategies"),
            patch.object(registry_module, "list_strategies", return_value=("supertrend_bollinger",)),
            patch.object(registry_module, "get_strategy_executor", return_value=executor),
        ):
            self.assertEqual(live_runner.main(), 1)

        report = json.loads((self.root / "reports" / "ST_BB.json").read_text())
        self.assertFalse(report["completed"])
        self.assertTrue(report["fail_closed"])
        self.assertEqual(report["mode"], "STRATEGY_EXECUTION_HALTED")
        self.assertTrue(any("Strategy execution halted" in item for item in report["errors"]))

    def test_b_balanced_entry_is_counted_in_live_report(self):
        self.configure_environment(
            account="B_BALANCED", strategy="b_balanced_3x", live="true"
        )
        client = self.client_for("56479424")
        executor = Mock(return_value={
            "mode": "B_BALANCED_CYCLE",
            "opened_positions": [{"symbol": "BTC-SWAP-USDT", "side": "LONG"}],
            "closed_positions": [],
            "not_traded_opportunities": [],
        })
        import toobit.strategies as strategies_package
        import toobit.strategies.registry as registry_module

        with (
            patch.object(live_runner, "ToobitFuturesClient", return_value=client),
            patch.object(live_runner, "_notify", return_value={"status": "sent"}),
            patch.object(strategies_package, "load_builtin_strategies"),
            patch.object(
                registry_module, "list_strategies", return_value=("b_balanced_3x",)
            ),
            patch.object(
                registry_module, "get_strategy_executor", return_value=executor
            ),
        ):
            self.assertEqual(live_runner.main(), 0)

        report = json.loads(
            (self.root / "reports" / "B_BALANCED.json").read_text()
        )
        self.assertEqual(report["orders_submitted"], 1)
        self.assertEqual(len(report["positions_opened"]), 1)


if __name__ == "__main__":
    unittest.main()
