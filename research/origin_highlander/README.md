# Origin First Touch + Highlander + ML — isolated Toobit research

**Status: isolated deterministic setup/entry/exit engine and sequential Highlander level state machine implemented. Full 54-feature ML parity, model training, Toobit data validation, and backtest are not complete.**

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
- [x] Implement independent deterministic engulf setup, delayed activation, 1m outcome resolver, configurable R-cost, and UTC data validation in strategy_engine.py.
- [x] Implement sequential Highlander-style level lifecycle and event-time snapshots in highlander_levels.py.
- [ ] Implement full confluence/54-feature parity with activation-time-safe 1H/4H/BTC features.
- [x] Add regression tests for setup close-time availability and rejection of pre-close activation.
- [ ] Add full strategy outcome/ambiguity regression matrix and Highlander state-transition tests.
- [x] Add a manual, public-data-only Toobit OHLCV/mark-price collector and artifact workflow; collector execution and live API compatibility are still pending.\n- [ ] Execute collection in GitHub Actions; inspect symbol coverage, pagination, candle gaps and endpoint compatibility.\n- [ ] Collect historical funding rates after confirming their exact pagination and retention behavior.
- [ ] Train CatBoost with fold-local fitting, purged/embargoed labels, and leakage-safe walk-forward splits.
- [ ] Run walk-forward backtest with Toobit-specific costs and execution rules.
- [ ] Compare results to a simple baseline and publish reproducible artifacts.

No stage after the scaffold is claimed complete.


## Data collection (manual, research branch only)

The workflow `.github/workflows/origin-highlander-collect-data.yml` downloads public market data only. It does not use API keys, private account endpoints, or trading permissions.

1. Open **Actions** in GitHub.
2. Select **Origin Highlander - collect Toobit research data**.
3. Choose **Run workflow** on branch `research/origin-highlander-toobit`.
4. Start with a short range (for example 3-7 days) and the default symbol universe.
5. Download the artifact and inspect `manifest.json` before using any CSV.

The collector writes 1m and 1h OHLCV candles, and 1m/1h mark-price candles unless skipped. It retains only fully closed candles, uses Toobit's exchange-info contract list rather than guessing symbol names, records gaps, and fails closed on stalled pagination or unexpected response shapes. Artifacts expire after 14 days.

**Important:** The collector has not yet been executed against Toobit's live public API. The offline unit tests are not proof that Toobit accepts every requested symbol/interval or that historical coverage is complete. Funding history is not included yet. Do not start a strategy backtest until the artifact manifest and raw data have been independently validated.
