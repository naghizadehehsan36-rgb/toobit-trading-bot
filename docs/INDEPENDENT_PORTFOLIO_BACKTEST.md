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
