# UniversalMACD — Toobit 5m research

Isolated research workflow only. It does not import live trading code, read API secrets, or place orders.

## Method
- Reads active USDT-M perpetual symbols from public Toobit exchange metadata.
- Paginates public 5-minute klines from the requested UTC start date.
- Saves raw OHLCV CSVs, coverage and gap counts, trade log, and JSON metrics.
- Compares upstream defaults with a corrected sell interval.
- Uses next-candle-open fills, 1x exposure, per-side fee and slippage, original ROI table and -31.8% stoploss.

## Source defect found
Upstream declares sell max = -0.02323 and sell min = -0.00707, then calls
`umacd.between(sell_umacd_min, sell_umacd_max)`. The lower bound is therefore
greater than the upper bound and the exit signal never occurs. The corrected
range is `between(-0.02323, -0.00707)`. Buy bounds are already ordered correctly.

## Limitations
- Source strategy is long-only with spot-style ROI/stoploss. Toobit USDT-M
  perpetual candles are used as a 1x price-series proxy.
- Funding payments are not included; report flags this explicitly.
- Default fee is 0.06% per side and slippage 0.05% per side; these are research
  assumptions, not a claim about a specific account's fee tier.
- If stoploss and ROI are both touched within one candle, stoploss is applied first.
- No hyperparameter optimization. Only the inverted sell bounds are corrected.

## Run
GitHub Actions → "UniversalMACD Toobit 5m research backtest" → Run workflow.
No API keys or secrets are required. The ZIP artifact contains datasets and reports.


## Coverage gate
The report probes the first requested UTC day directly and records whether it is available.
A backtest with incomplete requested-range coverage is explicitly marked exploratory
and invalid for a strategy approval decision. The Toobit endpoint has so far returned
only approximately 3,500 5m candles per contract in our first retrieval; the exact
historical limit is being verified rather than assumed.
