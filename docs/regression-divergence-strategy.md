# Regression Divergence — isolated strategy four

Strategy ID: `regression_divergence`  
Account label: `REG_DIVERGENCE`  
Instrument: `ETH-SWAP-USDT` perpetual  
Reference market: `BTC-SWAP-USDT`  
Signal timeframe: completed UTC daily sessions assembled from Toobit 12h candles.

## Research rules preserved

The checked-in research implementation uses one ETH position at a time, with BTC only as the reference series. It calculates one-day percentage returns, fits a 50-observation rolling linear regression of ETH return on BTC return, and defines raw divergence as predicted ETH return minus actual ETH return. The divergence index is normalized over 50 observations and smoothed over two observations. Entries are the union of divergence reversal and 30-session channel/trend-correlation signals. Divergence reversal uses the 75/20 extremes, a six-session lookback and the BTC three-session return direction. Trend entries require a 30-session close breakout and absolute time/price correlation of at least 0.70.

Exits use the opposing divergence/trend condition, a 15-calendar-day maximum holding period, and a 2.5 ATR(10) trailing stop anchored to the last four daily bars; the trailing stop is active only when price is on the adverse side of the 20-day simple moving average. Signals are evaluated on completed bars; the research backtest enters/exits at the following session open except for intrabar stop execution.

Research execution assumptions: 0.06% fee per side and 0.05% adverse slippage per side. The research backtest is single-position and compounds the entire account equity per trade (100% notional allocation, 1x exposure assumption). No fixed position-risk percentage or legacy strategy risk limits are imported.

## Research result to keep in context

ETH versus BTC, 2024-01-01 through 2026-12-15 out-of-sample: 62 closed trades, PF 2.656, 50.00% win rate, compounded trade sequence +364.05%, maximum closed-trade drawdown -21.84%. The full 2022–2026 sample: 102 trades, PF 2.391. These are historical simulation results, not a forecast or guarantee. Funding costs were not included in that research run.

## Deployment state

The strategy has an independent live execution path for the dedicated account label `REG_DIVERGENCE` and expected Toobit UID `524026065`. API credentials are read only from the repository secrets `TOOBIT_REG_DIVERGENCE_API_KEY` and `TOOBIT_REG_DIVERGENCE_SECRET_KEY`; no credential values are stored in code.

The live executor keeps its own durable state file at `.state/REG_DIVERGENCE/regression_divergence.json`, including one owned ETH position, the last processed daily session, and pending IOC order intents. It writes the pending client order ID before submitting an order, reconciles the order by that ID after a restart, and never blindly resubmits an ambiguous order. It refuses to open a trade if any unowned position exists in the dedicated account or if the exchange minimum would exceed the 1x equity-notional capacity. Entries use a reconciled IOC limit order with the research slippage cap; exits use the reconciled IOC close path. It does not import the other strategies' fixed leverage, stop-loss, daily-loss, or position-count rules.

The dedicated live workflow is `.github/workflows/toobit-regression-divergence-live.yml`. It is restricted to `main`, runs on a five-minute schedule, restores only this account's latest durable state artifact, and uses the repository-level `TOOBIT_LIVE_TRADING_ENABLED` gate. The existing three-account live workflow and the three existing account mappings are not changed by this addition.

To avoid late entries that diverge materially from the backtest, new entries are accepted only within 15 minutes of the completed daily session close; otherwise that session is marked processed and the entry is skipped. Exits still act on the first run that observes the completed daily exit condition. The trailing stop checks whether the daily high/low touched the 2.5 ATR level and applies the 20-day SMA filter, then closes through a bounded-slippage IOC; because the runner is scheduled, the actual fill can occur after the historical stop touch. Live fills can differ due to workflow scheduling, spread, liquidity, fees, and funding. The backtest did not include funding. The exchange IOC slippage cap is 0.05% per side, matching the research adverse-slippage assumption; actual fee rates are exchange/account dependent. Historical backtest performance is not a forecast or guarantee.
