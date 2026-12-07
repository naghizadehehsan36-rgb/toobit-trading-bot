from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from unittest.mock import Mock

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "run_isolated_strategy_live.py"
SPEC = importlib.util.spec_from_file_location("isolated_live_runner", SCRIPT)
assert SPEC and SPEC.loader
live_runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(live_runner)


def _environment(monkeypatch, tmp_path, account="ST_BB", strategy="supertrend_bollinger", live="false"):
    monkeypatch.setenv("TOOBIT_ACCOUNT_LABEL", account)
    monkeypatch.setenv("TOOBIT_STRATEGY_ID", strategy)
    monkeypatch.setenv("TOOBIT_API_KEY", "not-a-real-key")
    monkeypatch.setenv("TOOBIT_API_SECRET", "not-a-real-secret")
    monkeypatch.setenv("TOOBIT_ACCOUNT_STATE_DIR", str(tmp_path / account))
    monkeypatch.setenv("TOOBIT_LIVE_REPORT_PATH", str(tmp_path / "reports" / f"{account}.json"))
    monkeypatch.setenv("TOOBIT_LIVE_TRADING_ENABLED", live)


def test_closed_gate_verifies_identity_without_running_strategy(monkeypatch, tmp_path):
    _environment(monkeypatch, tmp_path)
    client = Mock()
    client._request.return_value = {"code": 200, "data": {"userId": "298058271"}}
    monkeypatch.setattr(live_runner, "ToobitFuturesClient", lambda **kwargs: client)
    monkeypatch.setattr(live_runner, "_notify", lambda *args: {"status": "sent"})
    assert live_runner.main() == 0
    state_dir = tmp_path / "ST_BB"
    manifest = json.loads((state_dir / "ownership.json").read_text())
    assert manifest == {
        "version": 1,
        "account": "ST_BB",
        "user_id": "298058271",
        "strategy_id": "supertrend_bollinger",
    }
    assert not (state_dir / "supertrend_bollinger.json").exists()
    report = json.loads((tmp_path / "reports" / "ST_BB.json").read_text())
    assert report["mode"] == "LIVE_GATE_CLOSED"
    assert report["live_orders_allowed"] is False


def test_wrong_exchange_identity_fails_closed(monkeypatch, tmp_path):
    _environment(monkeypatch, tmp_path)
    client = Mock()
    client._request.return_value = {"code": 200, "data": {"userId": "129879917"}}
    monkeypatch.setattr(live_runner, "ToobitFuturesClient", lambda **kwargs: client)
    with pytest.raises(SystemExit, match="identity mismatch"):
        live_runner.main()
    assert not (tmp_path / "ST_BB" / "ownership.json").exists()


def test_state_manifest_mismatch_fails_closed(monkeypatch, tmp_path):
    _environment(monkeypatch, tmp_path)
    state_dir = tmp_path / "ST_BB"
    state_dir.mkdir()
    (state_dir / "ownership.json").write_text(json.dumps({
        "version": 1,
        "account": "DONCHIAN",
        "user_id": "129879917",
        "strategy_id": "ensemble_trend_following",
    }))
    client = Mock()
    client._request.return_value = {"code": 200, "data": {"userId": "298058271"}}
    monkeypatch.setattr(live_runner, "ToobitFuturesClient", lambda **kwargs: client)
    with pytest.raises(SystemExit, match="manifest mismatch"):
        live_runner.main()


def test_live_dispatches_only_the_mapped_strategy(monkeypatch, tmp_path):
    _environment(monkeypatch, tmp_path, live="true")
    client = Mock()
    client._request.return_value = {"code": 200, "data": {"userId": "129879917"}}
    monkeypatch.setattr(live_runner, "ToobitFuturesClient", lambda **kwargs: client)
    monkeypatch.setattr(live_runner, "_notify", lambda *args: {"status": "sent"})
    executor = Mock(return_value={
        "mode": "ENSEMBLE_PORTFOLIO_RECONCILED",
        "entry_orders_sent": 0,
        "opened_positions": [],
        "closed_positions": [],
        "not_traded_opportunities": [],
    })
    registry = Mock()
    registry.load_builtin_strategies = Mock()
    registry.list_strategies = Mock(return_value=("ensemble_trend_following",))
    registry.get_strategy_executor = Mock(return_value=executor)
    monkeypatch.setattr(
        "toobit.strategies.load_builtin_strategies",
        registry.load_builtin_strategies,
    )
    monkeypatch.setattr(
        "toobit.strategies.registry.list_strategies",
        registry.list_strategies,
    )
    monkeypatch.setattr(
        "toobit.strategies.registry.get_strategy_executor",
        registry.get_strategy_executor,
    )
    assert live_runner.main() == 0
    executor.assert_called_once_with(client, allow_entries=True, allow_exits=True)
    assert (tmp_path / "DONCHIAN" / "ensemble_trend_following.json").exists() is False
    report = json.loads((tmp_path / "reports" / "DONCHIAN.json").read_text())
    assert report["completed"] is True
