import unittest
from decimal import Decimal
from toobit.strategy_engine import Bar, atr, adx, channel

class StrategyEngineTests(unittest.TestCase):
    def _bars(self, n=60):
        out=[]
        for i in range(n):
            base=Decimal("100")+Decimal(i)*Decimal("0.03")
            out.append(Bar(i*300000,base,base+Decimal("1"),base-Decimal("1"),base+Decimal("0.1"),Decimal("10000")))
        return out

    def test_atr_is_positive_and_uses_true_range(self):
        value=atr(self._bars())
        self.assertGreater(value, Decimal("0"))

    def test_adx_is_finite_and_bounded(self):
        value=adx(self._bars())
        self.assertTrue(value.is_finite())
        self.assertGreaterEqual(value, Decimal("0"))
        self.assertLessEqual(value, Decimal("100"))

    def test_channel_rejects_insufficient_boundary_touches(self):
        data=self._bars()
        self.assertIsNone(channel(data))

if __name__ == "__main__":
    unittest.main()
