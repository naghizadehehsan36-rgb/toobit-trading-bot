import unittest
import pandas as pd
from train_catboost_walkforward import purged_walk_forward_splits, profit_factor

class PurgedWalkForwardTests(unittest.TestCase):
    def make_data(self):
        starts=pd.date_range("2024-01-01",periods=15,freq="MS",tz="UTC")
        rows=[]
        for i,t in enumerate(starts):
            rows.append({"activation_time":t,"close_time":t+pd.Timedelta(days=2)})
        # This label crosses the first test boundary and must be purged.
        rows.append({"activation_time":pd.Timestamp("2024-06-29",tz="UTC"),
                     "close_time":pd.Timestamp("2024-07-02",tz="UTC")})
        return pd.DataFrame(rows)

    def test_splits_are_chronological_and_purge_overlapping_labels(self):
        d,folds=purged_walk_forward_splits(self.make_data(),train_months=3,
            test_months=3,embargo_hours=24,min_train_rows=1,min_test_rows=1)
        self.assertTrue(folds)
        for train_idx,test_idx,start,end in folds:
            self.assertTrue((d.close_time.iloc[train_idx]<start-pd.Timedelta(hours=24)).all())
            self.assertTrue((d.activation_time.iloc[test_idx]>=start).all())
            self.assertTrue((d.activation_time.iloc[test_idx]<end).all())
            self.assertFalse(set(train_idx)&set(test_idx))

    def test_profit_factor_handles_no_losses(self):
        self.assertIsNone(profit_factor([1.0,2.0]))
        self.assertEqual(profit_factor([-1.0,0.5]),0.5)

if __name__=="__main__":unittest.main()
