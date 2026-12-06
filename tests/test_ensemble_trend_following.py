from decimal import Decimal
import json
import tempfile
import unittest
from pathlib import Path

from toobit.ensemble_trend_following import _signal, _target_weights, _close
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

class EnsembleStrategyTests(unittest.TestCase):
    def test_two_of_three_channel_votes_long(self):
        side, atr, score = _signal(bars_with_breakout(1))
        self.assertEqual((side, score), (1, 3))
        self.assertIsNotNone(atr)
        self.assertGreater(atr, 0)

    def test_two_of_three_channel_votes_short(self):
        side, atr, score = _signal(bars_with_breakout(-1))
        self.assertEqual((side, score), (-1, -3))
        self.assertIsNotNone(atr)
        self.assertGreater(atr, 0)

    def test_weighting_caps_each_symbol_and_gross(self):
        active=[{"symbol":f"S{i}","atr_pct":Decimal("0.01")} for i in range(8)]
        weights=_target_weights(active)
        self.assertEqual(len(weights),8)
        self.assertTrue(all(Decimal("0") < x <= Decimal("0.20") for x in weights.values()))
        self.assertLessEqual(sum(weights.values()),Decimal("1.0"))

    def test_position_state_preserves_long_and_short_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"ensemble.json"
            state=empty_state()
            state["positions"]={
                "BTC-SWAP-USDT|LONG":{"symbol":"BTC-SWAP-USDT","side":"LONG","quantity_contracts":"1","entry_price":"100"},
                "ETH-SWAP-USDT|SHORT":{"symbol":"ETH-SWAP-USDT","side":"SHORT","quantity_contracts":"2","entry_price":"200"},
            }
            save_state(path,state)
            loaded=load_state(path)
            self.assertEqual(set(loaded["positions"]),set(state["positions"]))

    def test_signal_exit_uses_ioc_without_creating_or_moving_a_stop(self):
        from unittest.mock import Mock
        client=Mock()
        client.close_position_with_ioc_and_preserve_stop.return_value={"closed":True}
        result=_close(client,"BTC-SWAP-USDT","SHORT")
        self.assertTrue(result["closed"])
        kwargs=client.close_position_with_ioc_and_preserve_stop.call_args.kwargs
        self.assertFalse(kwargs["require_stop"])
        self.assertEqual(kwargs["max_slippage"],Decimal("0.00045"))

    def test_state_rejects_mismatched_owner_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"ensemble.json"
            path.write_text(json.dumps({"version":1,"last_processed_session_ms":0,
                "positions":{"BTC|SHORT":{"symbol":"BTC","side":"LONG","quantity_contracts":"1","entry_price":"100"}}}))
            with self.assertRaises(ValueError):
                load_state(path)

if __name__ == "__main__":
    unittest.main()
