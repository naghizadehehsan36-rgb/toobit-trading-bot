# Toobit Trading Bot

A Python bot foundation for Toobit USDT-M perpetual futures.

## Read-only market monitoring

- `src/toobit/market_data.py` wraps documented public Futures market endpoints: server time, 24h contract tickers, book tickers, historical klines, depth, funding rates and open interest.
- Historical klines require explicit `startTime` and `endTime`; the scanner requests native completed 5m, 15m and 1h candles (100 bars per interval) so the EMA50 calculation has a longer 1h history.
- `src/toobit/market_analysis.py` validates completed candles, builds 15m/1h bars, calculates ATR(14), EMA20/EMA50, checks 9-candle breakouts, 24h turnover, volume expansion, spread, funding extremes, and the approved ATR entry-distance / oversized-candle rules.
- `src/toobit/scoring.py` implements direction-specific 0–100 component scores using Decimal arithmetic: 30% five-minute movement, 30% fifteen-minute movement, 25% volume expansion, and 15% one-hour trend. Movement scores interpolate from the required threshold to 3× that threshold; volume from 1.5× to 4.5× prior-20-candle mean; trend from 0.3% to 1.5%. Minimum total score is 65.
- `src/toobit/scan.py` produces a read-only watchlist, at most 10 Long and 10 Short candidates, and the strongest candidate. It has no order-placement calls. The signal-frequency calibration uses 0.6% / 1.0% minimum 5m / 15m moves (subject to ATR floors), at least 1.5× prior-20-candle volume, a 0.3% one-hour directional move, and a 9-candle breakout.
- `.github/workflows/toobit-market-scan.yml` runs the scan every five minutes and can also be started manually. It uses public market-data endpoints and no API secrets. The separate `.github/workflows/toobit-auto-entry.yml` runs the gated signal-to-entry cycle every five minutes; it selects only the strongest signal and retains the account-wide maximum-one-open-position rule.
- The 20-trades-per-week objective is a monitoring target, not a quota or guarantee. No trade is forced when the market offers no qualifying setup; actual filled entries can be lower because IOC limits may not fill and the account may already have one open position. Measure candidate counts, IOC fill rates, and closed positions over several weeks before judging whether the target is met.

## Live leverage API integration

- `GET /api/v1/exchangeInfo`: validates the contract and its current trading status.
- `GET /api/v1/futures/riskLimits?symbol=...`: reads current per-contract risk tiers and `maxLeverage` values.
- `POST /api/v2/futures/leverage`: sets leverage for one contract using a signed HMAC-SHA256 request.
- The client checks Toobit response fields before reporting that leverage was changed.
- `get_leverage_tiers(symbol, mark_price)` converts the exchange risk brackets into quote-notional tiers using the contract multiplier and current Mark Price. The documented `riskLimits.quantity` is treated as a contract-count cap; this unit interpretation must be confirmed against the live contract's returned risk tiers before enabling any order workflow.
- `src/toobit/sizing.py` calculates a risk-budgeted quantity, margin and leverage. It uses the initial stop policy of -32% margin ROI and rounds quantity down to exchange precision and LOT_SIZE increments.
- `build_position_plan(...)` is read-only: it fetches the live Mark Price, USDT available Futures balance, contract multiplier, quantity filters and current risk tiers. It does not set leverage or place orders.
- `configure_leverage_for_plan(...)` is a separate account mutation. It refuses to run if the contract has an open position or is not already in ISOLATED mode, rechecks the current tier, applies the plan leverage, then reads account leverage back to confirm it.
- Missing, malformed, non-contiguous or unmatched risk-tier data fails closed.

**Important:** Leverage selection is size-aware and is based on the planned quote notional. The plan caps allocated margin at both the requested risk budget divided by the 32% initial-stop loss fraction and the configured fraction of available Futures margin. Fees, funding, slippage, maintenance margin and liquidation distance are not included in the simple stop-loss budget; additional safety buffers and a liquidation-distance check are still required before live order execution. The legacy `set_max_leverage(symbol)` method is not suitable for sizing a position and must not be used by a strategy runner.

## Exit policy: margin ROI and Mark Price

The agreed strategy expresses profit and loss as a percentage of the margin allocated to an individual position (margin ROI), not as the underlying asset's raw price change.

- Initial stop: `-32%` margin ROI.
- At a peak ROI of `+64%`, move the stop to `0%` (break-even).
- At `+128%`, move the stop to `+64%`.
- At `+192%`, move the stop to `+128%`; continue locking the previous 64-percentage-point milestone at each new milestone.
- There is no fixed take-profit. The position is intended to exit only when its stop is triggered.
- Stop triggers must reference Toobit Mark Price, for both long and short positions.

`src/toobit/risk.py` contains pure calculations for the locked ROI level and its corresponding linear-contract trigger price. `set_position_stop_loss(...)` is the exchange execution method for a fixed stop, and it performs an open-order read-back check after the update. Fees, funding, slippage and liquidation distance are not included in the simplified ROI-to-price conversion. The stop must be placed and maintained on the exchange; a five-minute GitHub Actions poll alone is not protective enough.

## Position monitoring and exchange-side stop API

- `get_futures_positions(symbol=None, side=None)` reads open USDT-M positions from `GET /api/v1/futures/positions`.
- `set_position_stop_loss(...)` is an explicit live-account mutation using `POST /api/v1/futures/position/trading-stop` and hard-requires `MARK_PRICE`. It refuses to proceed unless exactly one matching open isolated position exists and the stop is on the protective side of the current Mark Price.
- After the POST, the client calls `GET /api/v2/futures/open-algo-orders?stopCategory=STOP_PROFIT_LOSS` and requires exactly one effective `ORDER_NEW` stop-loss with `triggerBy=MARK_PRICE`, matching symbol, position side and stop price, and full-position quantity coverage.
- The connection-check workflow does not call this live mutation. No live stop has yet been placed or verified on this account.
- Stop ROI calculations remain in `src/toobit/risk.py`. They are pure calculations and are not yet connected to a persistent peak-ROI tracker or automated stop amendment loop.

## Live execution safeguards and status

The repository is intentionally not yet authorized to open live positions. No automated entry, persistent peak-ROI state, scheduled five-minute strategy runner, complete fee/funding-aware loss cap, or liquidation-distance check is enabled. Position sizing is implemented as a read-only plan, and stop placement has exchange read-back verification in code, but neither has been validated against a live open position. These are still required before a controlled live trial. Do not enable live execution merely because the read-connection workflow succeeds.

## Credentials

Set `TOOBIT_API_KEY` and `TOOBIT_API_SECRET` as environment variables or protected GitHub Actions secrets. Never put credentials in source code or chat. Create a key with Futures/Contracts permission and withdrawals disabled.

## Tests

Run from the repository root:

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```

The `Python tests` GitHub Actions workflow runs the unit-test suite on pushes to `main`, pull requests, and manual dispatch. A passing test run validates mocked logic only; it does not validate live exchange order behavior.

## Live trading status

Live entry-order placement and the automated five-minute strategy runner are not implemented. Position sizing is implemented as a read-only plan, and the stop-update method performs Mark Price order read-back verification in code; neither has been exercised against a live position. Fee/funding-aware hard loss caps, liquidation-distance checks, persistent peak-ROI state, automated monitoring and end-to-end execution safeguards remain required before live trading.
