#!/usr/bin/env python3
"""Independent, read-only reconstruction of Origin First Touch on Toobit SOLUSDT.

The state machine follows the published Highlander/OFT event definitions.
Trade mechanics follow upstream backtest_oft.py. Higher-timeframe data is
timestamped at candle close to prevent look-ahead.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd
from catboost import CatBoostClassifier, CatBoostRegressor
from sklearn.metrics import brier_score_loss, mean_absolute_error, roc_auc_score

DATA = Path("research_data/toobit")
OUT = Path("research_output/origin_first_touch")
OUT.mkdir(parents=True, exist_ok=True)

ATR_LEN = 14
STOP_ATR_MULT = 1.5
TP_R_MULTIPLE = 2.0
MAX_BARS_OPEN = 96
COST_PER_TRADE_R = 0.04
MIN_BARS_BEFORE = 24
DIR_UP, DIR_DOWN = 1, -1
STATE_BREAK, STATE_ORIGIN, STATE_BROKEN_BSUT, STATE_BREAK_TOUCHED = range(4)


@dataclass
class Level:
    price: float
    direction: int
    created_bar: int
    level_id: int
    state: int = STATE_BREAK
    confirmed: bool = False
    first_touch_bar: Optional[int] = None
    touch_seen: bool = False
    gap1_seen: bool = False
    gap2_seen: bool = False
    origin_bar: Optional[int] = None
    deleted_bar: Optional[int] = None
    touches: list[int] = field(default_factory=list)


def load_ohlcv(symbol: str, interval: str) -> pd.DataFrame:
    path = DATA / f"{symbol}_{interval}.csv"
    if not path.exists():
        raise FileNotFoundError(f"Required Toobit dataset missing: {path}")
    df = pd.read_csv(path)
    required = {"open_time_ms", "open", "high", "low", "close", "volume"}
    if not required.issubset(df.columns):
        raise ValueError(f"{path} missing columns: {sorted(required - set(df.columns))}")
    df["time"] = pd.to_datetime(df["open_time_ms"], unit="ms", utc=True)
    df = df.set_index("time").sort_index()
    if df.index.has_duplicates:
        raise ValueError(f"Duplicate candle timestamps in {path}")
    if not df.index.is_monotonic_increasing:
        raise ValueError(f"Unsorted candle timestamps in {path}")
    return df[["open", "high", "low", "close", "volume"]].astype(float)


def highlander_events(df: pd.DataFrame) -> tuple[list[Level], list[dict]]:
    o, h, l, c = (df[k].to_numpy() for k in ("open", "high", "low", "close"))
    ts = df.index
    tick_size = max(float(c[0]) * 1e-5, 1e-6)
    min_range = tick_size * 3.0
    levels: list[Level] = []
    events: list[dict] = []
    next_id = 0

    def emit(i, name, lvl, before, after, confirmed=None, touch_count=None):
        events.append({
            "bar": i, "timestamp": ts[i], "event": name,
            "direction": lvl.direction, "price": lvl.price,
            "state_before": before, "state_after": after,
            "confirmed": lvl.confirmed if confirmed is None else confirmed,
            "touch_count": len(lvl.touches) if touch_count is None else touch_count,
            "level_id": lvl.level_id,
        })

    for i in range(len(df)):
        if i < 2:
            continue
        red, green = c[i] < o[i], c[i] > o[i]
        red1, green1 = c[i-1] < o[i-1], c[i-1] > o[i-1]
        red2, green2 = c[i-2] < o[i-2], c[i-2] > o[i-2]

        # A new level is created by the first candle of a two-candle colour run.
        candidates = []
        if red and red1 and not red2:
            candidates.append((h[i-1], DIR_DOWN))
        if green and green1 and not green2:
            candidates.append((l[i-1], DIR_UP))
        for price, direction in candidates:
            if h[i-1] - l[i-1] >= min_range:
                lvl = Level(float(price), direction, i, next_id)
                next_id += 1
                levels.append(lvl)
                emit(i, "level_created", lvl, -1, STATE_BREAK, False, 0)

        for lvl in levels:
            if lvl.deleted_bar is not None:
                continue
            price, direction, before = lvl.price, lvl.direction, lvl.state
            touch = h[i] >= price and l[i] <= price
            if direction == DIR_DOWN:
                reject, beyond = touch and c[i] < price, c[i] > price
                bsut_retest = l[i] <= price if lvl.state == STATE_BROKEN_BSUT else False
            else:
                reject, beyond = touch and c[i] > price, c[i] < price
                bsut_retest = h[i] >= price if lvl.state == STATE_BROKEN_BSUT else False

            if lvl.state == STATE_BREAK and not lvl.touch_seen and not touch:
                lvl.gap1_seen = True

            first_touch = (lvl.state == STATE_BREAK and not lvl.touch_seen
                           and lvl.gap1_seen and touch)
            if first_touch:
                lvl.touch_seen = True
                lvl.first_touch_bar = i
                lvl.state = STATE_BREAK_TOUCHED
                lvl.touches.append(i)
                emit(i, "first_touch", lvl, before, lvl.state)

            if lvl.state == STATE_BREAK_TOUCHED and lvl.touch_seen and not touch:
                lvl.gap2_seen = True

            promote = (lvl.state == STATE_BREAK_TOUCHED and lvl.touch_seen
                       and lvl.gap2_seen and reject)
            if promote:
                lvl.state = STATE_ORIGIN
                lvl.confirmed = False
                lvl.origin_bar = i
                lvl.touches.append(i)
                emit(i, "origin_confirmed", lvl, before, lvl.state, False)

            if lvl.state == STATE_ORIGIN and not lvl.confirmed:
                if direction == DIR_DOWN:
                    confirm = c[i] < o[i] and c[i-1] < o[i-1]
                else:
                    confirm = c[i] > o[i] and c[i-1] > o[i-1]
                if confirm:
                    lvl.confirmed = True

            if lvl.state == STATE_ORIGIN and i > (lvl.origin_bar or 0) and touch:
                origin_touches_so_far = sum(tb >= (lvl.origin_bar or 0) for tb in lvl.touches)
                if origin_touches_so_far == 0 or lvl.touches[-1] != i:
                    lvl.touches.append(i)
                origin_touches_after = sum(tb > (lvl.origin_bar or 0) for tb in lvl.touches)
                name = "origin_first_touch" if origin_touches_after == 1 else "origin_touch"
                emit(i, name, lvl, before, lvl.state)

            if lvl.state in (STATE_BREAK, STATE_BREAK_TOUCHED):
                if direction == DIR_DOWN:
                    body_through = touch and c[i] > price
                    wick_through = h[i] > price and c[i] <= price
                else:
                    body_through = touch and c[i] < price
                    wick_through = l[i] < price and c[i] >= price
                if body_through:
                    emit(i, "break_body", lvl, before, lvl.state)
                elif wick_through and touch:
                    emit(i, "break_wick", lvl, before, lvl.state)

            no_touch_close_beyond = (beyond and l[i] > price) if direction == DIR_DOWN else (beyond and h[i] < price)
            if lvl.state in (STATE_BREAK, STATE_BREAK_TOUCHED, STATE_ORIGIN) and no_touch_close_beyond:
                lvl.state = STATE_BROKEN_BSUT
                lvl.confirmed = False
                emit(i, "level_broken", lvl, before, lvl.state, False)

            if lvl.state == STATE_BROKEN_BSUT and bsut_retest:
                lvl.deleted_bar = i
                emit(i, "level_deleted", lvl, before, -1, False)

    return levels, events


def trend_from_close(close: pd.Series) -> pd.Series:
    sma20, sma50 = close.rolling(20).mean(), close.rolling(50).mean()
    return pd.Series(np.where(sma20 > sma50, 1, np.where(sma20 < sma50, -1, 0)),
                     index=close.index, dtype=int)


def build_dataset(sol: pd.DataFrame, btc: pd.DataFrame, events: list[dict], levels: list[Level]) -> tuple[pd.DataFrame, dict]:
    sol = sol.copy()
    prev_close = sol.close.shift(1)
    tr = pd.concat([(sol.high-sol.low).abs(), (sol.high-prev_close).abs(),
                    (sol.low-prev_close).abs()], axis=1).max(axis=1)
    sol["atr14"] = tr.rolling(ATR_LEN).mean()
    sol["atr_pct"] = sol.atr14 / sol.close
    sol["vol_ratio"] = sol.volume / sol.volume.rolling(20).mean()

    # Build only fully completed 4h SOL candles; drop incomplete edge buckets.
    grouped = sol.close.resample("4h", label="right", closed="left").agg(["last", "count"])
    sol4 = grouped.loc[grouped["count"] == 4, "last"]
    sol_trend = trend_from_close(sol4)

    # Toobit 4h timestamps are candle opens. Their close becomes known four hours later.
    btc_close = btc.close.copy()
    btc_close.index = btc_close.index + pd.Timedelta(hours=4)
    btc_trend = trend_from_close(btc_close)

    sol["htf_trend"] = sol_trend.reindex(sol.index, method="ffill").fillna(0).astype(int)
    sol["btc_trend"] = btc_trend.reindex(sol.index, method="ffill").fillna(0).astype(int)

    level_by_id = {lvl.level_id: lvl for lvl in levels}
    h, l, c = sol.high.to_numpy(), sol.low.to_numpy(), sol.close.to_numpy()
    atr, atr_pct = sol.atr14.to_numpy(), sol.atr_pct.to_numpy()
    vol_ratio = sol.vol_ratio.to_numpy()
    htf, btc_t = sol.htf_trend.to_numpy(), sol.btc_trend.to_numpy()
    rows = []
    skipped = {"early": 0, "no_atr": 0, "no_risk": 0}
    oft_events = [e for e in events if e["event"] == "origin_first_touch"]

    for event in oft_events:
        bar = int(event["bar"])
        if bar < MIN_BARS_BEFORE:
            skipped["early"] += 1
            continue
        direction, level_px = int(event["direction"]), float(event["price"])
        current_atr = atr[bar]
        if not np.isfinite(current_atr) or current_atr <= 0:
            skipped["no_atr"] += 1
            continue
        entry = float(c[bar])
        if direction == DIR_UP:
            stop = level_px - STOP_ATR_MULT * current_atr
            risk = entry - stop
            target = entry + TP_R_MULTIPLE * risk
        else:
            stop = level_px + STOP_ATR_MULT * current_atr
            risk = stop - entry
            target = entry - TP_R_MULTIPLE * risk
        if risk <= 0:
            skipped["no_risk"] += 1
            continue

        end = min(bar + 1 + MAX_BARS_OPEN, len(sol))
        if end <= bar + 1:
            skipped["no_risk"] += 1
            continue
        hs, ls = h[bar+1:end], l[bar+1:end]
        stop_hit, target_hit = ((ls <= stop, hs >= target) if direction == DIR_UP
                                else (hs >= stop, ls <= target))
        stop_idx = int(np.argmax(stop_hit)) if stop_hit.any() else len(stop_hit)
        target_idx = int(np.argmax(target_hit)) if target_hit.any() else len(target_hit)
        ambiguous = False
        if stop_hit.any() or target_hit.any():
            if stop_idx <= target_idx:
                exit_bar, exit_price, outcome, r_raw = bar + 1 + stop_idx, stop, "Loss", -1.0
                ambiguous = bool(stop_hit[stop_idx] and target_hit[stop_idx])
            else:
                exit_bar, exit_price, outcome, r_raw = bar + 1 + target_idx, target, "Win", TP_R_MULTIPLE
        else:
            exit_bar = end - 1
            exit_price = float(c[exit_bar])
            r_raw = ((exit_price-entry)/risk if direction == DIR_UP else (entry-exit_price)/risk)
            outcome = "Win" if r_raw > 0 else ("Loss" if r_raw < 0 else "Breakeven")

        level = level_by_id[int(event["level_id"])]
        ts = sol.index[bar]
        direction_label = "Long" if direction == DIR_UP else "Short"
        htf_label = "Bullish" if htf[bar] == 1 else ("Bearish" if htf[bar] == -1 else "Range")
        btc_label = "Up" if btc_t[bar] == 1 else ("Down" if btc_t[bar] == -1 else "Range")
        aligned = int((direction_label == "Long" and htf_label == "Bullish") or
                      (direction_label == "Short" and htf_label == "Bearish"))
        hour = ts.hour
        session = ("Asia" if hour < 7 else "London" if hour < 13 else
                   "NY-AM" if hour < 17 else "NY-PM" if hour < 22 else "Off-hours")
        origin_bar = level.origin_bar if level.origin_bar is not None else bar
        rows.append({
            "level_id": int(event["level_id"]), "signal_time": ts,
            "exit_time": sol.index[exit_bar], "bars_held": int(exit_bar-bar),
            "direction": direction_label, "entry": entry, "stop": stop,
            "tp": target, "exit_price": exit_price, "outcome": outcome,
            "r_raw": float(r_raw), "r_after_cost": float(r_raw-COST_PER_TRADE_R),
            "is_win": int(outcome == "Win"), "atr_pct": float(atr_pct[bar]),
            "atr_value": float(current_atr),
            "vol_ratio": float(vol_ratio[bar]) if np.isfinite(vol_ratio[bar]) else np.nan,
            "hour": int(hour), "day_of_week": ts.day_name()[:3],
            "month": int(ts.month), "year": int(ts.year), "session": session,
            "htf_trend": htf_label, "htf_aligned": aligned, "btc_trend": btc_label,
            "level_age_bars": bar-int(level.created_bar),
            "origin_age_bars": bar-int(origin_bar),
            "origin_confirmed_at_signal": int(event["confirmed"]),
            "ambiguous": ambiguous,
        })

    ds = pd.DataFrame(rows).sort_values("signal_time").reset_index(drop=True)
    if ds.empty:
        raise RuntimeError("No tradable Origin First Touch events were generated.")
    return ds, {"origin_first_touch_events": len(oft_events), "skipped": skipped}


def profit_factor(values: pd.Series) -> float | None:
    gains = float(values[values > 0].sum())
    losses = float(abs(values[values < 0].sum()))
    return gains / losses if losses else (None if gains == 0 else float("inf"))


def max_drawdown(values: pd.Series) -> float:
    equity = np.r_[0.0, values.to_numpy(dtype=float).cumsum()]
    return float((np.maximum.accumulate(equity) - equity).max())


def stats_for(ds: pd.DataFrame) -> dict:
    return {
        "trades": int(len(ds)),
        "wins": int((ds.outcome == "Win").sum()),
        "losses": int((ds.outcome == "Loss").sum()),
        "win_rate": float(ds.is_win.mean()),
        "avg_R_raw": float(ds.r_raw.mean()),
        "avg_R_after_cost": float(ds.r_after_cost.mean()),
        "net_R_after_cost": float(ds.r_after_cost.sum()),
        "profit_factor_raw": profit_factor(ds.r_raw),
        "profit_factor_after_cost": profit_factor(ds.r_after_cost),
        "max_drawdown_R": max_drawdown(ds.r_after_cost),
        "ambiguous_bars_assumed_stop": int(ds.ambiguous.sum()),
        "avg_bars_held": float(ds.bars_held.mean()),
        "first_signal_utc": str(ds.signal_time.min()),
        "last_signal_utc": str(ds.signal_time.max()),
    }


def train_and_evaluate(ds: pd.DataFrame) -> dict:
    if len(ds) < 100:
        raise RuntimeError(f"Insufficient events for temporal ML evaluation: {len(ds)} (need >=100).")
    cat_features = ["direction", "day_of_week", "session", "htf_trend", "btc_trend"]
    num_features = ["atr_pct", "atr_value", "vol_ratio", "hour", "month", "htf_aligned",
                    "level_age_bars", "origin_age_bars", "origin_confirmed_at_signal"]
    features = cat_features + num_features
    work = ds.copy()
    work["vol_ratio"] = work.vol_ratio.fillna(1.0)
    for col in cat_features:
        work[col] = work[col].astype(str)
    X = work[features]
    y = work.is_win.astype(int)
    y_r = work.r_after_cost.astype(float)

    n = len(work)
    i_train, i_valid = int(n*0.60), int(n*0.80)
    X_train, X_valid, X_test = X.iloc[:i_train], X.iloc[i_train:i_valid], X.iloc[i_valid:]
    y_train, y_valid, y_test = y.iloc[:i_train], y.iloc[i_train:i_valid], y.iloc[i_valid:]
    r_train, r_valid, r_test = y_r.iloc[:i_train], y_r.iloc[i_train:i_valid], y_r.iloc[i_valid:]
    if y_train.nunique() < 2 or y_valid.nunique() < 2 or y_test.nunique() < 2:
        raise RuntimeError("A chronological split contains only one class; reliable CatBoost evaluation is not possible.")

    cat_idx = [features.index(c) for c in cat_features]
    clf = CatBoostClassifier(iterations=2000, learning_rate=0.03, depth=6,
        cat_features=cat_idx, eval_metric="AUC", early_stopping_rounds=100,
        verbose=False, random_seed=42, l2_leaf_reg=5, allow_writing_files=False)
    clf.fit(X_train, y_train, eval_set=(X_valid, y_valid), use_best_model=True, verbose=False)

    reg = CatBoostRegressor(iterations=2000, learning_rate=0.03, depth=6,
        cat_features=cat_idx, loss_function="MAE", early_stopping_rounds=100,
        verbose=False, random_seed=42, l2_leaf_reg=5, allow_writing_files=False)
    reg.fit(X_train, r_train, eval_set=(X_valid, r_valid), use_best_model=True, verbose=False)

    p_test = clf.predict_proba(X_test)[:, 1]
    pred_r = reg.predict(X_test)
    test = work.iloc[i_valid:].copy().reset_index(drop=True)
    test["p_win"], test["pred_R"] = p_test, pred_r
    test.to_csv(OUT / "oos_predictions.csv", index=False)
    clf.save_model(str(OUT / "catboost_classifier.cbm"))
    reg.save_model(str(OUT / "catboost_regressor.cbm"))

    thresholds = []
    for threshold in (0.30, 0.35, 0.40, 0.45, 0.50, 0.55, 0.60):
        subset = test[test.p_win >= threshold]
        if len(subset):
            thresholds.append({
                "threshold": threshold, "trades": int(len(subset)),
                "win_rate": float(subset.is_win.mean()),
                "avg_R": float(subset.r_after_cost.mean()),
                "net_R": float(subset.r_after_cost.sum()),
                "profit_factor": profit_factor(subset.r_after_cost),
            })
    baseline = stats_for(test)
    auc = float(roc_auc_score(y_test, p_test))
    importances = sorted(
        [{"feature": f, "importance": float(v)} for f, v in zip(features, clf.get_feature_importance())],
        key=lambda x: x["importance"], reverse=True
    )
    return {
        "split": {
            "train": int(len(X_train)), "validation": int(len(X_valid)), "test": int(len(X_test)),
            "train_start": str(work.signal_time.iloc[0]), "train_end": str(work.signal_time.iloc[i_train-1]),
            "validation_start": str(work.signal_time.iloc[i_train]), "validation_end": str(work.signal_time.iloc[i_valid-1]),
            "test_start": str(work.signal_time.iloc[i_valid]), "test_end": str(work.signal_time.iloc[-1]),
        },
        "classifier": {
            "test_auc": auc, "test_brier": float(brier_score_loss(y_test, p_test)),
            "best_iteration": int(clf.best_iteration_),
        },
        "regressor": {
            "test_mae_R": float(mean_absolute_error(r_test, pred_r)),
            "best_iteration": int(reg.best_iteration_),
        },
        "oos_take_all": baseline,
        "oos_thresholds": thresholds,
        "classifier_feature_importance": importances,
    }


def main():
    sol = load_ohlcv("SOLUSDT", "1h")
    btc = load_ohlcv("BTCUSDT", "4h")
    if len(sol) < 500 or len(btc) < 100:
        raise RuntimeError("Insufficient Toobit SOL/BTC history for the selected 120-day OFT run.")
    levels, events = highlander_events(sol)
    ds, event_info = build_dataset(sol, btc, events, levels)
    ds.to_csv(OUT / "oft_dataset.csv", index=False)
    result = {
        "strategy": "Origin First Touch + Highlander",
        "venue": "Toobit",
        "symbol": "SOLUSDT",
        "signal_timeframe": "1h",
        "context": "SOLUSDT completed 4h trend and BTCUSDT completed 4h trend",
        "data": {
            "sol_1h_bars": int(len(sol)), "btc_4h_bars": int(len(btc)),
            "start_utc": str(sol.index.min()), "end_utc": str(sol.index.max()),
            "highlander_levels": int(len(levels)),
            "highlander_events": int(len(events)),
        },
        "event_processing": event_info,
        "full_period_backtest": stats_for(ds),
        "ml_evaluation": train_and_evaluate(ds),
        "limitations": [
            "The published OFT backtest is single-symbol SOL; this run therefore validates SOL only, not the full 14-symbol live scanner.",
            "Only 120 days of Toobit history were collected, producing a limited event sample.",
            "Trade-level equity is a sequential signal-event series; overlapping positions and portfolio capacity are not modeled.",
            "The upstream source contains no original CatBoost model weights or OFT training CSV, so these are newly trained Toobit models, not the author's pretrained models.",
            "Fee/funding/slippage are represented only by the upstream fixed 0.04R cost assumption; this is not a full exchange execution simulation.",
        ],
    }
    (OUT / "report.json").write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    print(json.dumps({
        "events": event_info,
        "backtest": result["full_period_backtest"],
        "ml": result["ml_evaluation"],
    }, indent=2, default=str))


if __name__ == "__main__":
    main()
