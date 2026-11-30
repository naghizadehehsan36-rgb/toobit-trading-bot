# Toobit Trading Bot

A Python bot foundation for Toobit USDT-M perpetual futures.

## Read-only market monitoring

- `src/toobit/market_data.py` wraps documented public Futures market endpoints: server time, 24h contract tickers, book tickers, historical klines, depth, funding rates and open interest.
- Historical klines require explicit `startTime` and `endTime`; the scanner requests native completed 5m, 15m and 1h candles (100 bars per interval) so the EMA50 calculation has a longer 1h history.
- `src/toobit/market_analysis.py` validates completed candles, builds 15m/1h bars, calculates ATR(14), EMA20/EMA50, checks 9-candle breakouts, 24h turnover, volume expansion, spread, funding extremes, and the approved ATR entry-distance / oversized-candle rules.
- `src/toobit/scoring.py` implements direction-specific 0–100 component scores using Decimal arithmetic: 30% five-minute movement, 30% fifteen-minute movement, 25% volume expansion, and 15% one-hour trend. Movement scores interpolate from the required threshold to 3× that threshold; volume from 1.5× to 4.5× prior-20-candle mean; trend from 0.3% to 1.5%. Minimum total score is 65.
- `src/toobit/scan.py` produces a read-only watchlist, at most 10 Long and 10 Short candidates, and the strongest candidate. It has no order-placement calls. The signal-frequency calibration uses 0.6% / 1.0% minimum 5m / 15m moves (subject to ATR floors), at least 1.5× prior-20-candle volume, a 0.3% one-hour directional move, and a 9-candle breakout.
- `.github/workflows/toobit-market-scan.yml` runs the scan every five minutes and can also be started manually. It uses public market-data endpoints and no API secrets. The separate `.github/workflows/toobit-auto-entry.yml` runs the gated signal-to-entry cycle every five minutes; it selects only the strongest signal and allows up to five account-wide open positions, blocking further entries at that limit.
- The 20-trades-per-week objective is a monitoring target, not a quota or guarantee. No trade is forced when the market offers no qualifying setup; actual filled entries can be lower because IOC limits may not fill and the account may already have one open position. Measure candidate counts, IOC fill rates, and closed positions over several weeks before judging whether the target is met.

## Live leverage API integration

- `GET /api/v1/exchangeInfo`: validates the contract and its current trading status.
- `GET /api/v1/futures/riskLimits?symbol=...`: reads current per-contract risk tiers and `maxLeverage` values.
- `POST /api/v2/futures/leverage`: sets leverage for one contract using a signed HMAC-SHA256 request.
- The client checks Toobit response fields before reporting that leverage was changed.
- `get_leverage_tiers(symbol, mark_price)` converts the exchange risk brackets into quote-notional tiers using the contract multiplier and current Mark Price. The documented `riskLimits.quantity` is treated as a contract-count cap; this unit interpretation must be confirmed against the live contract's returned risk tiers before enabling any order workflow.
- `src/toobit/sizing.py` calculates a risk-budgeted quantity, margin and leverage. Leverage is selected from the applicable exchange risk tier, with a bot policy range of 10x to 40x (never above 40x); quantity is rounded to exchange precision and LOT_SIZE increments. The initial stop policy remains -32% margin ROI.
- `build_position_plan(...)` is read-only: it fetches the live Mark Price, USDT available Futures balance, contract multiplier, quantity filters and current risk tiers. It does not set leverage or place orders.
- `configure_leverage_for_plan(...)` is a separate account mutation. It refuses to run if the contract has an open position or is not already in ISOLATED mode, rechecks the current tier, applies the plan leverage, then reads account leverage back to confirm it.
- Missing, malformed, non-contiguous or unmatched risk-tier data fails closed.

**Important:** Leverage selection is size-aware and is based on the planned quote notional. For each position, the bot selects the highest leverage permitted by that exact Toobit risk tier, capped at 40x. If Toobit permits less than 10x for the planned notional, the bot skips the trade rather than attempting to force an unsupported 10x setting. The plan caps allocated margin at both the requested risk budget divided by the 32% initial-stop loss fraction and the configured fraction of available Futures margin. Fees, funding, slippage, maintenance margin and liquidation distance are not included in the simple stop-loss budget; additional safety buffers and a liquidation-distance check are still required before live order execution. The legacy `set_max_leverage(symbol)` helper is capped too, but is not suitable for sizing a position and must not be used by a strategy runner.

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

A gated five-minute signal-to-entry cycle is implemented in `scripts/run_entry_cycle.py` and `.github/workflows/toobit-auto-entry.yml`. It is preview-only unless both `TOOBIT_AUTO_ENTRY_ENABLED` and `TOOBIT_LIVE_TRADING_ENABLED` are set to `true`; this workflow selects only the strongest candidate and refuses a new entry while any account position is open. Live sizing uses a 2.00 USDT target and hard maximum per-position margin, a 0.64 USDT maximum initial stop-loss amount, and a 6.00 USDT all-in per-trade risk ceiling and a 6.00 USDT daily loss lock; calculated fees/slippage/funding remain explicitly reserved. Quantity is sized toward the target margin, rounded down to valid exchange steps, and may be lower when account allocation or contract tiers require it. The 20% available-margin allocation cap remains in force. The LIMIT/IOC order preflight requires a fresh order book, at least 3× order-value depth, and no more than 0.30% slippage. Any non-zero fill is reconciled and must receive a verified exchange-side MARK_PRICE stop. The entry cycle also fetches account-derived UTC daily PnL before every live entry and blocks entries at the 6.00 USDT daily loss threshold; failure to fetch/validate that snapshot fails closed. The position-manager workflow has its own explicit enable gates. These controls have mocked test coverage, but that is not proof of correct live exchange behavior; liquidation-distance verification and a controlled live-position validation remain outstanding.

## Credentials

Set `TOOBIT_API_KEY` and `TOOBIT_API_SECRET` as environment variables or protected GitHub Actions secrets. Never put credentials in source code or chat. Create a key with Futures/Contracts permission and withdrawals disabled.

## Tests

Run from the repository root:

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```

The `Python tests` GitHub Actions workflow runs the unit-test suite on pushes to `main`, pull requests, and manual dispatch. A passing test run validates mocked logic only; it does not validate live exchange order behavior.

## Live trading status

The five-minute gated entry cycle, IOC order placement, immediate MARK_PRICE stop protection, persisted position state, and scheduled position manager are implemented in code. Whether live entry is actually enabled depends on the repository variables and protected API secrets; their current values were not inspected in this change. Unit and mocked integration tests cannot substitute for a carefully monitored live-position validation. Do not weaken the 6.00 USDT all-in per-trade risk cap, 2.00 USDT target/maximum position-margin cap, 0.64 USDT stop-loss cap, 6.00 USDT daily loss limit, account-wide maximum-five-open-positions invariant, isolated-margin requirement, 0.30% IOC slippage cap, 3× depth requirement, or exchange-side MARK_PRICE stop verification merely to hit a weekly trade-count target.


### One-shot live test entry (manual dispatch only)

The `Toobit gated auto-entry cycle` workflow exposes an opt-in
`one_shot_test_entry` checkbox for manual `workflow_dispatch` runs. Leave it
unchecked for normal signal-based operation. When explicitly checked, the cycle uniformly selects one currently
TRADING USDT-margined linear contract from Toobit's exchange contract list and
independently randomizes LONG or SHORT. It does not use momentum, turnover,
spread, candle, or order-book rules to choose the symbol or direction. This is
not an unrestricted exchange order: mandatory execution/account protections
remain active, including valid contract metadata, daily-loss lock, available
margin allocation, maximum five account-wide positions, exchange risk-tier and
minimum-quantity checks, 2.00 USDT maximum position margin, 0.64 USDT initial
stop-loss cap, 6.00 USDT all-in risk ceiling, LIMIT/IOC slippage and depth
preflight, and verified exchange-side MARK_PRICE stop protection. If any
mandatory check fails, no order is sent. The cycle attempts at most one entry
order per workflow run.
The workflow's scheduled runs always set this test flag to false.

A successful fill is handed to the existing position-state and position-manager
flow and is managed under the normal ROI stop/trailing rules. The manual
workflow must be dispatched only once for the requested test; do not click
Run workflow a second time if the first run's outcome is delayed or ambiguous.
Reconcile the Toobit account and workflow logs first.
