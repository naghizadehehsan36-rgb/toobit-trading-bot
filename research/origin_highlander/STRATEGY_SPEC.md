# Independent Origin First Touch + Highlander strategy specification

Status: deterministic signal/entry/exit engine implemented in `strategy_engine.py`; sequential Highlander-style level lifecycle and event-time snapshots implemented in `highlander_levels.py`.
Full 54-feature confluence parity, CatBoost walk-forward training, and Toobit cost calibration remain incomplete.

## Source and attribution
Behavioral reference: GraemeBuch/algorithmic-trading-bot (README.md,
highlander.py, test_new_symbols.py, sol_1min_backtest.py). This repository
contains an independent implementation, not a copied upstream file. No
upstream license file was found during the review; verify licensing/permission
before redistributing upstream source or model artifacts.

## Deterministic setup rules
- Signal timeframe: 1 hour.
- Bullish engulf: previous candle bearish, current candle bullish, current
  close strictly above previous high.
- Bearish engulf: previous candle bullish, current candle bearish, current
  close strictly below previous low.
- The signal is not actionable until the engulf candle closes.
- Long: origin = previous low; entry = previous high.
- Short: origin = previous high; entry = previous low.
- Let Rng = previous high - previous low. Long/short stop is
  origin -/+ 0.5*Rng; Fib 1.618 and 2.618 levels are origin +/- 1.618*Rng
  and origin +/- 2.618*Rng.
- Activation: first 1-minute touch of entry after setup availability and
  within 50 hours. No activation means no trade.
- Outcome: 1-minute monitoring, BE moves to entry after Fib 1.618, TP at Fib
  2.618, initial stop at the setup stop; maximum holding period 200 hours.
- Gross winner R = 1.618/1.5. Reference research used 0.04R total cost, but
  that is not a Toobit estimate. Cost is configurable and must be calibrated
  from Toobit fees, spread, slippage, and funding before performance testing.

## Timestamp and execution safeguards
- All indexes must be timezone-aware UTC and strictly increasing/unique.
- OHLCV bars are indexed by open time. A 1H signal becomes available at
  open_time + 1 hour.
- Activation scanning starts at/after signal availability; touches inside the
  still-forming engulf candle are not eligible.
- Missing minute data is not silently replaced with hourly data.
- Ambiguous same-minute stop/target cases use the next minute open where
  available; otherwise the adverse outcome is selected.
- A trade that does not hit stop/BE/TP within 200 hours is currently omitted
  (timeout policy requires explicit review before production backtest).

## Highlander level lifecycle
`highlander_levels.py` models level creation from a two-candle colour sequence, the required no-touch gap before first touch, the second no-touch gap before origin promotion, origin confirmation, break/broken/retest deletion events, and event availability at the triggering hourly candle close. `level_state_at` hides any event that was not yet available at the requested event time. The implementation is isolated and requires broader parity fixtures against independently reviewed reference cases before being considered fully validated.

## ML and confluence requirements not yet ported
The upstream model schema has 54 features: 5 categorical features
(direction, session, HTF trend, BTC trend, day) and 49 numeric features
covering activation/ATR, candle quality, Highlander support/resistance
confluence, and nearest 1H/4H level relationships. The original ML threshold
is P(win) >= 0.50; upstream rolling windows use at least 6 months training
and 3-month OOS steps. These settings are reference defaults, not validated
Toobit settings.

Before a full strategy claim or PF report:
1. Implement event-time-correct Highlander level snapshots and all 54 features.
2. Implement purged/embargoed chronological CatBoost training with fold-local
   preprocessing; labels must not overlap train/test periods.
3. Validate 1H/4H/BTC feature availability against each activation timestamp.
4. Decide and test the timeout treatment and portfolio concurrency rules.
5. Calibrate Toobit maker/taker fees, spread/slippage and funding from actual
   market/contract data.
6. Run synthetic regression tests, then a short Toobit data integration test,
   then full walk-forward OOS.


## Independent 54-column feature builder (research implementation)
`feature_engine.py` now emits five categorical and 49 numeric columns, with a
fixed schema asserted at runtime. It includes activation timing, H1/H4 and BTC
trend/momentum/volatility/candle context, and nearest live Highlander level
snapshots. H4 candles are aggregated only from four contiguous, fully closed
H1 candles. Highlander state is reconstructed sequentially and queried at the
activation timestamp; events after that timestamp are excluded.

Important limitation: this is a clean-room, independently defined 54-column
schema based on the broad feature groups described in the public reference. It
is **not yet proven to match the upstream model's exact 54 feature names,
formulas, units, or categorical encodings**. In particular, its candle and
level metrics are provisional engineering definitions. It must not be used to
claim model parity or train a purported replica of the upstream CatBoost model.
The next audit must extract and compare every upstream feature definition,
then either map it exactly with event-time safeguards or document each
intentional deviation.

The feature tests include schema cardinality, complete H4 grouping, closed-bar
eligibility, finite numeric values, and invariance to mutations of future bars.


## Audited upstream 54-feature schema and CatBoost training
The provisional feature schema has been replaced by the exact ordered feature
names from upstream test_new_symbols.py: five categorical columns
(direction/session/htf_trend/btc_trend/day) and 49 numeric columns. Formula
families and per-column definitions are documented in
UPSTREAM_54_FEATURE_AUDIT.md. The feature builder reconstructs the original
ATR, volatility, candle-quality, session, SMA-trend, support/resistance,
confluence, and H1/H4 entry/origin-level measurements.

Temporal safeguards intentionally correct source timing hazards:
- H1 measurements use only bars closed by the feature event time.
- H4 candles are aggregated from four contiguous H1 bars and become usable
  only after the fourth H1 bar closes.
- BTC H4 trend is likewise queried only from closed bars.
- Highlander levels are reconstructed from a prefix ending at the event time.
- Tick-size proxies are derived from prices available at the corresponding
  feature event, not from the end of the full historical dataset.

The level-state machine remains the independent implementation in this
repository, not bit-for-bit parity with upstream highlander.py. Thus exact
feature-name and formula-family mapping is implemented, but exact values for
level-dependent features still require fixture-by-fixture parity validation.

train_catboost_walkforward.py implements rolling six-month training and
three-month OOS windows, 24-hour default embargo, label-interval purging,
an inner chronological validation slice for early stopping, fold-local numeric
imputation, and categorical handling. The outer OOS fold is never used for
early stopping. CatBoost is an optional dependency and is imported only when
the training command is run.

Training has not yet been executed: no validated Toobit-labelled dataset has
been collected. The default 0.50 threshold and 0.04R reference cost are not
Toobit-calibrated. No Profit Factor or performance claim is made.

## Isolation
This package has no Toobit private API, account access, credentials, order
placement, leverage selection, or live bot imports. It is research-only.
