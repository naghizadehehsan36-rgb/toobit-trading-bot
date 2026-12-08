# Origin First Touch + Highlander + ML — isolated Toobit research

**Status: scaffold only. No strategy port, model training, market-data download, or backtest has been completed.**

## Safety boundary

- This work lives only under research/origin_highlander/ on branch research/origin-highlander-toobit.
- It does not import src/toobit, modify the strategy registry, or change any production workflow.
- No credentials, account endpoints, orders, leverage changes, or live execution.
- Research data and trained model artifacts must remain outside Git (use workflow artifacts).

## Upstream source

Reference implementation: https://github.com/GraemeBuch/algorithmic-trading-bot

The upstream README describes a CatBoost classifier and reports walk-forward results. Those reported metrics are unverified and must not be treated as expected Toobit performance. The source appears to combine Binance-derived signal/training data with Bitget execution; this project must independently reproduce the signal and execution assumptions using Toobit data where available.

## Audit items to resolve before any performance claim

1. 4h resampling leakage: a left-labelled 4h bar contains information through its close. A signal inside that interval must not see the final 4h OHLC/indicator values.
2. Activation-bar leakage: if activation occurs inside a 1h bar, that bar's final close/high/low/ATR is not yet known.
3. Engulf-bar alignment: features for an engulf event become available only when that 1h candle closes.
4. Live/backtest parity: map each event to the latest source bar whose close timestamp is less than or equal to the event timestamp.
5. Market/execution parity: document Toobit contract symbol mapping, fees, spread/slippage, funding settlements, mark-price stop assumptions, and minimum tick/quantity constraints.
6. ML validation: use chronological walk-forward splits; fit preprocessing and CatBoost only on each training fold; prevent label overlap/embargo leakage; report per-fold and aggregate results.

## Timestamp rule

For a bar with open time t and duration d, its data is available at t + d, not at t. At event time e, select the last bar satisfying t + d <= e. If no such bar exists, skip the event. Never fall forward to a future bar.

The helper in time_alignment.py implements this rule. test_time_alignment.py tests exact boundary behavior.

## Planned stages

- [x] Create isolated research branch and scaffold.
- [x] Add conservative closed-bar alignment helper and synthetic boundary tests.
- [ ] Port upstream signal/label logic into this directory, preserving source attribution.
- [ ] Add regression tests for each audited leakage location.
- [ ] Collect Toobit OHLCV, mark-price candles and funding where endpoints/history permit; record coverage and gaps.
- [ ] Train CatBoost with fold-local fitting and leakage-safe labels.
- [ ] Run walk-forward backtest with Toobit-specific costs and execution rules.
- [ ] Compare results to a simple baseline and publish reproducible artifacts.

No stage after the scaffold is claimed complete.
