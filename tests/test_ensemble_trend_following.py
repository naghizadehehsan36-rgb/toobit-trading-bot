from decimal import Decimal
import pytest

from toobit.ensemble_trend_following import _signal, _target_weights, CHANNELS
from toobit.ensemble_state import empty_state, load_state, save_state
from toobit.supertrend_bollinger import DailyBar

def bars_with_breakout(direction: int):
    rows=[]
    for i in range(101):
        if i<100:
            rows.append(DailyBar(i*86400000,(i+1)*86400000,
                Decimal("95"),Decimal("100"),Decimal("90"),Decimal("95"),Decimal("1")))
        else:
            close=Decimal("101") if direction>0 else Decimal("89")
            rows.append(DailyBar(i*86400000,(i+1)*86400000,
                close,close+1,close-1,close,Decimal("1")))
    return rows

def test_ensemble_requires_two_of_three_channel_votes_long():
    side, atr, score = _signal(bars_with_breakout(1))
    assert side == 1
    assert score == 3
    assert atr is not None and atr > 0

def test_ensemble_requires_two_of_three_channel_votes_short():
    side, atr, score = _signal(bars_with_breakout(-1))
    assert side == -1
    assert score == -3
    assert atr is not None and atr > 0

def test_ensemble_weighting_caps_each_symbol_and_gross():
    active=[{"symbol":f"S{i}","atr_pct":Decimal("0.01")} for i in range(8)]
    weights=_target_weights(active)
    assert len(weights)==8
    assert all(Decimal("0") < x <= Decimal("0.20") for x in weights.values())
    assert sum(weights.values()) <= Decimal("1.0")

def test_ensemble_position_state_preserves_long_and_short_ownership(tmp_path):
    path=tmp_path/"ensemble.json"
    state=empty_state()
    state["positions"]={
        "BTC-SWAP-USDT|LONG":{"symbol":"BTC-SWAP-USDT","side":"LONG","quantity_contracts":"1","entry_price":"100"},
        "ETH-SWAP-USDT|SHORT":{"symbol":"ETH-SWAP-USDT","side":"SHORT","quantity_contracts":"2","entry_price":"200"},
    }
    save_state(path,state)
    loaded=load_state(path)
    assert set(loaded["positions"]) == set(state["positions"])

def test_ensemble_state_rejects_mismatched_owner_key(tmp_path):
    path=tmp_path/"ensemble.json"
    path.write_text('{"version":1,"last_processed_session_ms":0,"positions":{"BTC|SHORT":{"symbol":"BTC","side":"LONG","quantity_contracts":"1","entry_price":"100"}}}')
    with pytest.raises(ValueError):
        load_state(path)
