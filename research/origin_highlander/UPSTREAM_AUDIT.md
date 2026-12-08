# Upstream code audit — Origin First Touch / Highlander / ML

Reviewed upstream files: test_new_symbols.py, sol_1min_backtest.py, multi_1min_backtest.py and live_signals.py in https://github.com/GraemeBuch/algorithmic-trading-bot

## Confirmed concerns in the inspected implementation

1. 4h regime feature alignment in test_new_symbols.py: the source resamples hourly closes into 4h bars, then maps the left-labelled resample index to hourly event timestamps. A 4h bar labelled 00:00 represents the interval ending 04:00. Using its final close for an event at 01:00 is future information.
2. Activation feature alignment in add_confluence(): activation timestamps are mapped to the latest 1h index label, then that row's close and ATR are read. An activation inside that hour can therefore use final values from a candle that has not closed.
3. Engulf features: the engulf candle's final OHLC-based features are only available after that candle closes. The port must preserve the event close timestamp and not treat the candle open timestamp as its availability time.
4. 1m execution path: the 1m implementation is the closest candidate for a faithful event/entry simulation, but its source dependencies, labels, and stop ambiguity rules still require a complete port and dedicated tests. No claim is made that this port has been completed.

## Required porting rules

- Store timestamps as UTC.
- Treat each candle as available at open_time + timeframe.
- At event time, select the last bar whose close time is <= event time.
- For activation, use the exact 1m activation timestamp when the strategy requires intrabar timing.
- Preserve the upstream stop/target ambiguity policy explicitly and test it; do not silently simplify.
- Rebuild 4h bars from Toobit 1h data only after checking missing hours and alignment.
- Keep all feature engineering and CatBoost fitting fold-local to prevent ML leakage.
- Purge/embargo overlapping trade labels across chronological train/test boundaries.
- Include realistic Toobit fees, slippage, funding settlements and mark-price stop execution.

## What this audit does NOT establish

It does not prove that the reported upstream profit factors are reproducible. It does not establish a Toobit win rate, expectancy, profit factor, drawdown, or trade count. No Toobit historical dataset has yet been collected or backtested in this branch.
