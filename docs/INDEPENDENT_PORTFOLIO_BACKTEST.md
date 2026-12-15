# Independent portfolio backtest engine

This is a read-only aggregation layer. It does not import exchange clients, read API
secrets, or submit orders. It intentionally keeps the four strategy engines isolated.

## Input contract

Place two CSV files in `research-data/portfolio-input/`:

`strategy_daily_returns.csv`
```csv
date,strategy,net_return
2026-01-01,ST_BB,0.0012
2026-01-01,DONCHIAN,0
2026-01-01,B_BALANCED,-0.002
2026-01-01,REG_DIVERGENCE,0
```

`strategy_trades.csv`
```csv
strategy,net_return
ST_BB,0.014
DONCHIAN,-0.003
B_BALANCED,0.021
REG_DIVERGENCE,0.008
```

Returns are decimal fractions. Every strategy must include every date in the same
comparison window, with explicit zero-return rows on flat days. The default portfolio
allocation is 25% to each strategy, fixed for the full run. This is a baseline
comparison assumption, not a change to any live strategy's sizing or account rules.

## Metrics

Per strategy and portfolio: cumulative return, CAGR, maximum drawdown and daily
profit factor. Per strategy: trade count and trade-level profit factor. The report
also includes daily-return correlations.

The aggregation engine is deliberately separate from signal generation. A strategy
adapter must produce its daily net returns and completed-trade net returns from
Toobit historical data using that strategy's own exact rules and realistic fees,
slippage and funding coverage. The engine rejects missing strategies, duplicate
rows and non-identical date indexes rather than silently filling or inventing data.

## Run

```bash
python scripts/research/portfolio_backtest_engine.py \
  --data research-data/portfolio-input \
  --out research-data/portfolio-backtest.json
python -m unittest discover -s scripts/research -p 'test_portfolio_backtest_engine.py' -v
```

The manual GitHub Actions workflow runs tests, validates the input schema, and uploads
the JSON report. It does not collect data or run strategy adapters.

## Strategy replay adapters

The B_BALANCED adapter is available:

```bash
python scripts/research/replay_b_balanced_adapter.py --data research-data --out research-data/strategy-adapters
```

It reuses the production `BBalancedRunner.warmup()/tick()` state machine, anchors
the warmup buffer to a UTC 4h boundary, compounds completed trade PnL, and marks
an open position to market at each daily close. Entry-side fee/slippage is
recognized while open; full round-trip costs are booked by the production
TradeRecord at exit. This adapter has been committed but still requires an
actual run and independent reconciliation before its equity curve is certified.
Historical order-book fills are not available.

The ST_BB, DONCHIAN and REG_DIVERGENCE adapters remain pending. Do not combine
partial adapter files into the four-strategy portfolio input until all four
have the same validated daily index and comparable equity accounting.


## Verified native strategy contracts (source inspection)

The following source-level rules were checked against the strategy modules on the PR base commit. They are replay requirements, not newly introduced portfolio rules.

- **ST_BB:** long-only daily signals; 1x gross exposure; maximum 20% notional per symbol; equal target allocation across active symbols, capped at 20%; signal-false exits; 20% rebalance band; no fixed TP/SL. The strategy's own order path caps adverse execution slippage at 0.045%. A replay must model close/reopen rebalances, not treat each signal transition as an independent fixed-size trade.
- **DONCHIAN:** long and short; 20/55/100 Donchian horizons with at least two aligned votes; inverse-ATR target weights capped at 20% per symbol; 1x maximum gross exposure; positions exit when the two-of-three alignment is lost. The strategy order path also caps adverse execution slippage at 0.045%. Replays must preserve daily session alignment and recompute active-symbol weights at each completed session.
- **B_BALANCED:** the adapter uses the production runner's MarketBar, BBalancedRunner.warmup() and tick() interface. Its native TradeRecord includes trade_id, entry/exit timestamps, entry type, actual_frac, gross/funding/cost/net PnL and exit reason. The revised adapter marks open positions to market daily and anchors the 4h RSI warmup to UTC boundaries; it still needs a real data run and reconciliation.

## Accounting gates before portfolio results

1. Convert each strategy's native position sizing to return on its own starting equity, including the strategy's leverage/notional multiplier exactly once.
2. Use next executable bar prices for signal-driven orders; apply the strategy's documented fee and slippage assumptions. Do not treat the live slippage cap as proof of a historical fill price.
3. Mark open positions to market on every shared daily timestamp. Keep realized and unrealized PnL separate; include funding only for settlements actually covered by the historical funding file.
4. Rebalance the four-account portfolio only at the declared portfolio level. Do not silently transfer capital between isolated live strategy accounts.
5. Report both the common-overlap window and each strategy's own available-history window. Never extend a shorter data series with fabricated prices or returns.


A dedicated manual validation workflow, `.github/workflows/toobit-bbalanced-adapter-validation.yml`, downloads the existing historical-data artifact (default run ID `48005905540`), executes the production B_BALANCED replay, and uploads its daily equity/trade CSVs and report. Run it from Actions before treating the adapter output as validated.
