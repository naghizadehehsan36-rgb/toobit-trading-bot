"""Purged, embargoed chronological CatBoost walk-forward training.

Input CSV must contain the 54 feature columns plus activation_time, close_time,
and outcome. Each label interval [activation_time, close_time] must be complete.
No random split is used. CatBoost is imported lazily so split logic can be tested
without the optional ML dependency.
"""
from __future__ import annotations
import argparse, json
from pathlib import Path
import numpy as np
import pandas as pd

from feature_engine import FEATURES, CAT_FEATURES, NUM_FEATURES

def purged_walk_forward_splits(frame, train_months=6, test_months=3,
                               embargo_hours=24, min_train_rows=100,
                               min_test_rows=1):
    required={"activation_time","close_time"}
    if not required.issubset(frame.columns):
        raise ValueError(f"missing columns: {sorted(required-set(frame.columns))}")
    d=frame.copy()
    d["activation_time"]=pd.to_datetime(d.activation_time,utc=True)
    d["close_time"]=pd.to_datetime(d.close_time,utc=True)
    if d[["activation_time","close_time"]].isna().any().any():
        raise ValueError("missing trade interval timestamps")
    if (d.close_time<d.activation_time).any():
        raise ValueError("close_time precedes activation_time")
    d=d.sort_values(["activation_time","close_time"]).reset_index(drop=True)
    start=d.activation_time.min().ceil("D")
    end=d.activation_time.max()
    test_start=start+pd.DateOffset(months=train_months)
    previous_test_end=None
    folds=[]
    while test_start<=end:
        test_end=test_start+pd.DateOffset(months=test_months)
        embargo=pd.Timedelta(hours=embargo_hours)
        train_start=test_start-pd.DateOffset(months=train_months)
        train_cutoff=test_start-embargo
        train_mask=(d.activation_time>=train_start)&(d.activation_time<train_cutoff)&(d.close_time<train_cutoff)
        if previous_test_end is not None:
            train_mask &= ~((d.activation_time>=previous_test_end)&
                            (d.activation_time<previous_test_end+embargo))
        test_mask=(d.activation_time>=test_start)&(d.activation_time<test_end)
        train_idx=np.flatnonzero(train_mask.to_numpy())
        test_idx=np.flatnonzero(test_mask.to_numpy())
        if len(train_idx)>=min_train_rows and len(test_idx)>=min_test_rows:
            # Defensive interval assertion: no train label reaches test boundary.
            if (d.close_time.iloc[train_idx]>=test_start).any():
                raise AssertionError("purging failure: training label overlaps test")
            folds.append((train_idx,test_idx,test_start,test_end))
        previous_test_end=test_end
        test_start=test_end
    return d,folds

def profit_factor(values):
    v=np.asarray(values,dtype=float)
    gains=v[v>0].sum(); losses=-v[v<0].sum()
    return float(gains/losses) if losses>0 else (None if gains>0 else 0.0)

def run_walk_forward(csv_path, output_dir, train_months=6, test_months=3,
                     embargo_hours=24, probability_threshold=0.50,
                     min_train_rows=100):
    try:
        from catboost import CatBoostClassifier
    except ImportError as exc:
        raise RuntimeError("Install optional dependency: pip install catboost") from exc
    ds=pd.read_csv(csv_path,parse_dates=["activation_time","close_time"])
    missing=set(FEATURES+["activation_time","close_time","outcome"])-set(ds.columns)
    if missing: raise ValueError(f"dataset missing columns: {sorted(missing)}")
    ds=ds.dropna(subset=["activation_time","close_time","outcome"]).copy()
    ds["label"]=(ds.outcome=="win").astype(int)
    # Drop unresolved / unsupported outcomes; do not infer a label for timeouts.
    ds=ds[ds.outcome.isin(["win","be_stop","full_stop"])].copy()
    ordered,folds=purged_walk_forward_splits(
        ds,train_months,test_months,embargo_hours,min_train_rows,1)
    if not folds: raise ValueError("No eligible walk-forward folds; more labelled history is required")
    out=Path(output_dir);out.mkdir(parents=True,exist_ok=True)
    predictions=[];fold_reports=[]
    cat_idx=[FEATURES.index(c) for c in CAT_FEATURES]
    for fold_no,(tr,te,ts,te_end) in enumerate(folds,1):
        train=ordered.iloc[tr];test=ordered.iloc[te]
        # Inner chronological validation split. Outer OOS test is never used
        # for early stopping or model selection.
        train_times=train.activation_time.sort_values().reset_index(drop=True)
        val_start=train_times.iloc[int(len(train_times)*0.8)]
        inner_cutoff=val_start-pd.Timedelta(hours=embargo_hours)
        fit=train[(train.activation_time<inner_cutoff)&(train.close_time<inner_cutoff)]
        valid=train[train.activation_time>=val_start]
        if len(fit)<min_train_rows or valid.empty:
            fold_reports.append({"fold":fold_no,"start":str(ts),"end":str(te_end),
                                 "train_n":len(train),"test_n":len(test),"status":"skipped_no_inner_validation"})
            continue
        Xfit=fit[FEATURES].copy();Xval=valid[FEATURES].copy();Xte=test[FEATURES].copy()
        # Fold-local imputation parameters are fitted on fit rows only.
        medians=Xfit[NUM_FEATURES].replace([np.inf,-np.inf],np.nan).median().fillna(0.0)
        for x in (Xfit,Xval,Xte):
            x.loc[:,NUM_FEATURES]=x[NUM_FEATURES].replace([np.inf,-np.inf],np.nan).fillna(medians)
            for col in CAT_FEATURES:x[col]=x[col].fillna("Unknown").astype(str)
        yfit=fit.label.astype(int);yval=valid.label.astype(int);yte=test.label.astype(int)
        if yfit.nunique()<2 or yval.nunique()<2:
        if yfit.nunique()<2 or yval.nunique()<2:
            fold_reports.append({"fold":fold_no,"start":str(ts),"end":str(te_end),
                                 "train_n":len(train),"test_n":len(test),"status":"skipped_single_class_train"})
            continue
        model=CatBoostClassifier(iterations=1200,learning_rate=0.03,depth=6,
            loss_function="Logloss",eval_metric="AUC",l2_leaf_reg=5,
            random_seed=42,verbose=False,allow_writing_files=False,
            cat_features=cat_idx,early_stopping_rounds=100)
        model.fit(Xfit,yfit,eval_set=(Xval,yval),use_best_model=True,verbose=False)
        prob=model.predict_proba(Xte)[:,1]
        rmap={"win":1.618/1.5-0.04,"be_stop":-0.04,"full_stop":-1.04}
        realized=test.outcome.map(rmap).astype(float).to_numpy()
        take=prob>=probability_threshold
        fold_pred=test[["activation_time","close_time","outcome"]].copy()
        fold_pred["fold"]=fold_no;fold_pred["p_win"]=prob
        fold_pred["taken"]=take;fold_pred["realized_r"]=realized
        predictions.append(fold_pred)
        selected=realized[take]
        fold_reports.append({
            "fold":fold_no,"start":str(ts),"end":str(te_end),
            "train_n":len(train),"test_n":len(test),"selected_n":int(take.sum()),
            "validation_auc":model.get_best_score().get("validation",{}).get("AUC"),
            "selected_win_rate":float(test.loc[take,"label"].mean()) if take.any() else None,
            "selected_profit_factor":profit_factor(selected),
            "selected_net_r":float(selected.sum()),
            "status":"trained",
        })
        model.save_model(str(out/f"catboost_fold_{fold_no:02d}.cbm"))
    pred=pd.concat(predictions,ignore_index=True) if predictions else pd.DataFrame()
    if not pred.empty: pred.to_csv(out/"oos_predictions.csv",index=False)
    report={"feature_schema":FEATURES,"cat_features":CAT_FEATURES,
        "train_months":train_months,"test_months":test_months,
        "embargo_hours":embargo_hours,"probability_threshold":probability_threshold,
        "folds":fold_reports,"oos_rows":len(pred),
        "warning":"Research-only. Results are not a Toobit backtest unless the input dataset uses validated Toobit fills, costs, funding and mark-price outcomes."}
    (out/"walk_forward_report.json").write_text(json.dumps(report,indent=2,allow_nan=False))
    return report

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--csv",required=True);p.add_argument("--output",default="artifacts/origin_highlander")
    p.add_argument("--train-months",type=int,default=6);p.add_argument("--test-months",type=int,default=3)
    p.add_argument("--embargo-hours",type=int,default=24);p.add_argument("--threshold",type=float,default=.50)
    p.add_argument("--min-train-rows",type=int,default=100)
    a=p.parse_args()
    report=run_walk_forward(a.csv,a.output,a.train_months,a.test_months,a.embargo_hours,a.threshold,a.min_train_rows)
    print(json.dumps(report,indent=2,allow_nan=False))
if __name__=="__main__":main()
