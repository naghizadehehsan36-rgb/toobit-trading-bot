# Upstream 54-feature formula audit

Reference: GraemeBuch/algorithmic-trading-bot, primarily test_new_symbols.py
(CAT_FEATURES, NUM_FEATURES, build_trades, add_confluence,
add_entry_level_features) and highlander.py. Reviewed on 2026-12-08.
This is a clean-room formula reconstruction; no upstream implementation file
was copied into this repository.

## Exact ordered schema

Categorical (5):
1. direction
2. session
3. htf_trend
4. btc_trend
5. day

Numeric (49), in upstream order:
1 bars_to_activation; 2 atr_pct_at_act; 3 atr_pct_at_eng; 4 rng_pct;
5 stop_pct; 6 tp1618_pct; 7 rng_to_atr; 8 vol_ratio; 9 hour; 10 month;
11 htf_aligned; 12 support_present; 13 support_dist_pct; 14 support_dist_atr;
15 support_is_origin; 16 support_confirmed; 17 support_dir_matches;
18 resistance_present; 19 resistance_dist_pct; 20 resistance_dist_atr;
21 resistance_is_origin; 22 resistance_confirmed; 23 confluence_score;
24 body_pct; 25 upper_wick_pct; 26 lower_wick_pct; 27 engulf_ratio;
28 entry_1h_at_level; 29 entry_1h_dist_atr; 30 entry_1h_is_origin;
31 entry_1h_is_ft; 32 entry_1h_is_broken; 33 entry_1h_dir_match;
34 entry_4h_at_level; 35 entry_4h_dist_atr; 36 entry_4h_is_origin;
37 entry_4h_is_ft; 38 entry_4h_is_broken; 39 entry_4h_dir_match;
40 origin_1h_dist_atr; 41 origin_1h_is_origin; 42 origin_1h_is_ft;
43 origin_1h_is_broken; 44 origin_1h_dir_match; 45 origin_4h_dist_atr;
46 origin_4h_is_origin; 47 origin_4h_is_ft; 48 origin_4h_is_broken;
49 origin_4h_dir_match.

## Formula mapping

- bars_to_activation = activation H1 bar index minus engulf H1 bar index.
- atr_pct_at_act / atr_pct_at_eng = rolling-14 simple mean True Range divided
  by the close of the respective H1 bar.
- rng_pct = previous (origin) candle high-low range / entry * 100.
- stop_pct = abs(entry-stop) / entry * 100; stop is origin minus/plus 0.5
  previous-candle range, so risk is 1.5 times that range.
- tp1618_pct = abs(Fib 1.618-entry) / entry * 100.
- rng_to_atr = previous-candle range / ATR(14) on engulf candle.
- vol_ratio = engulf-candle volume / rolling-20 mean volume at engulf candle;
  non-finite fallback is 1.0.
- hour, month, day, session are taken from activation timestamp. Session
  buckets: Asia [00,07), London [07,13), NY-AM [13,17), NY-PM [17,22),
  Off-hours [22,24). Day is abbreviated English weekday.
- htf_trend = 4H close SMA20 compared with SMA50 (Bullish/Bearish/Range).
  btc_trend = BTC 4H close SMA20 vs SMA50 (Up/Down/Range).
  htf_aligned is 1 for Long+Bullish or Short+Bearish.
- support/resistance features use nearest active Highlander level above/below
  activation-hour close; broken levels excluded. Distances are percent and
  ATR(14) multiples. Support side depends on trade direction. Confluence score
  adds: support distance <1 ATR, support is origin, support confirmed,
  support direction matches, then subtracts 1 for an origin resistance within
  1.5 ATR.
- body_pct, upper_wick_pct, lower_wick_pct = engulf-candle body/wicks divided
  by engulf-candle range, rounded to 3 decimals. engulf_ratio = engulf-candle
  range / previous candle range, rounded to 3 decimals.
- entry_* and origin_* level features use the nearest eligible Highlander
  level to entry/origin on H1 and H4 at engulf-candle close. Eligible states
  are ORIGIN, BROKEN and BREAK_TOUCHED. *_at_level is 1 when distance <=2 ATR.
  State flags indicate ORIGIN/BREAK_TOUCHED/BROKEN; direction-match is based
  on Long with UP or Short with DOWN.

## Differences and look-ahead corrections

The previous provisional feature_engine.py schema was not the upstream schema.
It has been replaced with the exact ordered names above and the formula
families described here.

The public reference has two timing hazards that are intentionally corrected:
1. It resamples H1 to H4 with left labels and then looks up the current H4
   aggregate at an engulfing timestamp. That can expose a still-forming 4H
   candle. This implementation only emits H4 groups containing four
   contiguous H1 bars whose close times are <= the feature event time.
2. Some reference confluence lookups use the H1 bar containing activation and
   its close even if activation occurs before that H1 bar closes. This
   implementation uses only H1 bars whose close times are <= activation.

The original upstream Highlander state machine is described in highlander.py.
This repository uses its independent sequential state machine. Therefore
Highlander level state parity is not claimed to be bit-for-bit proven. The
numeric feature definitions are reconstructed, but feature values depending
on the state machine must be validated against reviewed fixture cases.

## CatBoost walk-forward protocol

train_catboost_walkforward.py:
- rolling 6-month training windows, 3-month OOS test windows;
- training labels must close before the test boundary minus embargo;
- default 24-hour embargo around fold boundaries;
- inner chronological validation split within the training window;
- early stopping uses only inner validation, never the outer OOS test;
- numeric imputation medians are fitted on the inner fit subset only;
- no random shuffle;
- unresolved outcomes are excluded, not silently labelled;
- threshold defaults to the upstream reference 0.50 and remains configurable.

No model is trained and no performance metric is asserted by unit tests. A
real Toobit training run still requires a fully collected, audited dataset,
including Toobit execution/cost/funding and mark-price outcome labels.
