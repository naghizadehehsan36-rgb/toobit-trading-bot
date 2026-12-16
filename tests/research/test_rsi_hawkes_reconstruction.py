import importlib.util
from pathlib import Path
import numpy as np
import pandas as pd

spec=importlib.util.spec_from_file_location("rsi_hawkes",Path("scripts/research/replay_rsi_hawkes_mtf.py"))
mod=importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)

def frame(index,base):
    close=base+np.sin(np.arange(len(index))/7)*base*.025+np.arange(len(index))*base*.0001
    return pd.DataFrame({"open":close,"high":close*1.008,"low":close*.992,"close":close,"volume":1000.0},index=index)

def test_smoke():
    idx4=pd.date_range("2024-01-01",periods=900,freq="4h",tz="UTC")
    idxd=pd.date_range("2023-11-01",periods=180,freq="1D",tz="UTC")
    report,trades=mod.run(frame(idx4,40000),frame(idxd,40000))
    assert report["bars_4h"]==900
    assert report["bars_1d"]==180
    assert isinstance(trades,list)
    assert "profit_factor" in report
    assert report["source_code_status"].startswith("original author code")
