from decimal import Decimal
from pathlib import Path

from toobit.ensemble_state import empty_state as empty_donchian, load_state as load_donchian, save_state as save_donchian
from toobit.ensemble_trend_following import _recover_pending_orders
from toobit.portfolio import _recover_pending_strategy_orders
from toobit.strategy_state import empty_state as empty_supertrend, load_strategy_state, save_strategy_state


class FakeClient:
    def __init__(self, symbol, side, qty, price):
        self.symbol = symbol
        self.side = side
        self.qty = str(qty)
        self.price = str(price)

    def get_regular_order(self, *, client_order_id):
        return {
            "clientOrderId": client_order_id,
            "symbol": self.symbol,
            "side": "BUY" if self.side == "LONG" else "SELL",
            "positionSide": self.side,
            "type": "LIMIT",
            "timeInForce": "IOC",
            "status": "FILLED",
            "origQty": self.qty,
            "executedQty": self.qty,
            "avgPrice": self.price,
        }

    def get_futures_positions(self):
        return [{
            "symbol": self.symbol, "side": self.side,
            "position": self.qty, "avgPrice": self.price,
        }]


def test_supertrend_pending_ioc_is_recovered_without_resubmission(tmp_path, monkeypatch):
    state = empty_supertrend()
    client_id = "stbb-0123456789abcdef01234567"
    state["pending_orders"][client_id] = {
        "client_order_id": client_id, "symbol": "BTC-SWAP-USDT",
        "side": "LONG", "quantity_contracts": "0.1",
        "created_at_ms": 1234,
    }
    path = tmp_path / "stbb.json"
    save_strategy_state(path, state)
    monkeypatch.setenv("TOOBIT_STRATEGY_STATE_PATH", str(path))

    recovered = _recover_pending_strategy_orders(
        FakeClient("BTC-SWAP-USDT", "LONG", "0.1", "100"), state
    )

    assert recovered[0]["client_order_id"] == client_id
    loaded = load_strategy_state(path)
    assert loaded["pending_orders"] == {}
    assert loaded["positions"]["BTC-SWAP-USDT|LONG"]["quantity_contracts"] == "0.1"


def test_donchian_pending_ioc_is_recovered_without_resubmission(tmp_path):
    state = empty_donchian()
    client_id = "donchian-0123456789abcdef01234567"
    state["pending_orders"][client_id] = {
        "client_order_id": client_id, "symbol": "ETH-SWAP-USDT",
        "side": "SHORT", "quantity_contracts": "0.2",
        "created_at_ms": 2345,
    }
    path = tmp_path / "donchian.json"
    save_donchian(path, state)

    recovered = _recover_pending_orders(
        FakeClient("ETH-SWAP-USDT", "SHORT", "0.2", "200"), state, str(path)
    )

    assert recovered[0]["client_order_id"] == client_id
    loaded = load_donchian(path)
    assert loaded["pending_orders"] == {}
    assert loaded["positions"]["ETH-SWAP-USDT|SHORT"]["quantity_contracts"] == "0.2"


def test_supertrend_exit_uses_reconciled_ioc_close_not_flash_close(tmp_path, monkeypatch):
    from unittest.mock import Mock, patch
    from toobit.portfolio import _close_strategy_position

    state = empty_supertrend()
    state["positions"]["BTC-SWAP-USDT|LONG"] = {
        "symbol": "BTC-SWAP-USDT", "side": "LONG",
        "quantity_contracts": "0.1", "entry_price": "100",
    }
    path = tmp_path / "stbb-exit.json"
    save_strategy_state(path, state)
    monkeypatch.setenv("TOOBIT_STRATEGY_STATE_PATH", str(path))
    client = Mock()
    client.close_position_with_ioc_and_preserve_stop.return_value = {"closed": True}
    with patch("toobit.portfolio._open_positions", return_value=[{
        "symbol": "BTC-SWAP-USDT", "side": "LONG", "position": "0.1",
    }]):
        result = _close_strategy_position(client, state, "BTC-SWAP-USDT")
    assert result["closed"] is True
    kwargs = client.close_position_with_ioc_and_preserve_stop.call_args.kwargs
    assert kwargs["allow_live_close"] is True
    assert kwargs["require_stop"] is False
    assert kwargs["require_isolated"] is True
    client.flash_close_position.assert_not_called()
    client.cancel_position_exit_orders.assert_called_once_with("BTC-SWAP-USDT", "LONG")
