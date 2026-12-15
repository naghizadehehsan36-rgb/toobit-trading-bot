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

This PR adds the pure signal engine and a read-only isolated preview only. It intentionally does not place, close, or modify exchange orders. Live execution is blocked until the dedicated Toobit subaccount is created, its API key/secret are stored as `TOOBIT_REG_DIVERGENCE_API_KEY` and `TOOBIT_REG_DIVERGENCE_SECRET_KEY`, and the account's expected Toobit user ID is stored as repository variable `TOOBIT_REG_DIVERGENCE_USER_ID`. After preview identity and signal checks pass, the order lifecycle can be enabled in a separate reviewed change. The three existing account mappings and state files remain unchanged.
