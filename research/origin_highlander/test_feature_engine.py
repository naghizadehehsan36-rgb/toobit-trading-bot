import unittest
import pandas as pd
import numpy as np
from feature_engine import FEATURES,CAT_FEATURES,NUM_FEATURES,complete_h4,session_of

def frame(n=16):
    idx=pd.date_range("2025-01-01",periods=n,freq="1h",tz="UTC")
    c=100+np.arange(n)*.1
    return pd.DataFrame({"open":c-.02,"high":c+.1,"low":c-.1,"close":c,"volume":1000.},index=idx)

class AuditedFeatureSchemaTests(unittest.TestCase):
    def test_exact_upstream_schema_cardinality(self):
        self.assertEqual(len(CAT_FEATURES),5)
        self.assertEqual(len(NUM_FEATURES),49)
        self.assertEqual(len(FEATURES),54)
        self.assertEqual(FEATURES[:5],["direction","session","htf_trend","btc_trend","day"])
        self.assertEqual(FEATURES[5],"bars_to_activation")
        self.assertEqual(FEATURES[-1],"origin_4h_dir_match")
        self.assertEqual(len(set(FEATURES)),54)

    def test_h4_requires_four_closed_contiguous_h1_bars(self):
        h1=frame(12)
        before=complete_h4(h1,pd.Timestamp("2025-01-01 07:30",tz="UTC"))
        self.assertEqual(list(before.index),[pd.Timestamp("2025-01-01 00:00",tz="UTC")])
        at_close=complete_h4(h1,pd.Timestamp("2025-01-01 08:00",tz="UTC"))
        self.assertEqual(len(at_close),2)
        self.assertEqual(at_close.index[-1],pd.Timestamp("2025-01-01 04:00",tz="UTC"))

    def test_session_boundaries_match_upstream(self):
        self.assertEqual(session_of(0),"Asia")
        self.assertEqual(session_of(7),"London")
        self.assertEqual(session_of(13),"NY-AM")
        self.assertEqual(session_of(17),"NY-PM")
        self.assertEqual(session_of(22),"Off-hours")

if __name__=="__main__":unittest.main()
