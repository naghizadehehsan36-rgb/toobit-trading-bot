# RSI Divergence + Hawkes + Multi-Timeframe — reconstructed test

## Original-code audit
The referenced author's public repository contains README.md and result images only. No `btc_deploy.py`, source modules, or the referenced BTC CSV files were present in the checked current tree or earlier commit trees. This is therefore an independent reconstruction, not an exact reproduction.

## Disclosed reconstruction assumptions
- Toobit BTC-SWAP-USDT, 4h execution bars and daily trend confirmation.
- RSI(14); swing pivots use 3 bars left and 3 bars right, with signals only after right-side confirmation.
- Bullish divergence: confirmed lower price low and higher RSI low; bearish divergence is the inverse.
- Daily confirmation: EMA(50)/EMA(200) alignment and daily RSI(14) above 50 for longs / below 50 for shorts.
- Hawkes volatility gate: exponential self-exciting intensity on absolute-return shocks, with shock threshold at rolling 90th percentile and intensity gate at rolling 40th percentile.
- Entry at next 4h open; one BTC position at a time.
- Initial stop 2 ATR(14); trailing stop 3 ATR; max hold 60 4h bars; opposite divergence or daily trend flip exits.
- Fee interpreted as 0.15% per side from README's ambiguous "per trade" value; slippage assumed 0.05% per side. 1x exposure.
- No funding, spread/order-book replay, liquidation or exact exchange fills.

## Important
The reported author PF 3.53 / 61 trades is unverified and is not a target to tune against. Do not optimize parameters on the test period. Compare the reconstructed result only as a new hypothesis. The script outputs closed trades, PF, compounded trade-sequence return and trade-sequence drawdown; these are not a fully marked-to-market portfolio equity curve.
