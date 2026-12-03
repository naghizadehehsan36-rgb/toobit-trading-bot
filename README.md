# Toobit Trading Bot

A Python bot foundation for Toobit USDT-M perpetual futures.

## Read-only market monitoring

- `src/toobit/market_data.py` wraps Toobit's public Futures market endpoints used by the scanner, including completed klines, order-book depth, funding, open interest, global long/short account ratio, and recent public trades.
- `src/toobit/market_analysis.py` validates completed 5m candles and identifies directional momentum when the absolute close-to-close move over the last 30 minutes is strictly greater than 4%. The 24h quote turnover must be strictly greater than 1,000,000 USDT. Spread (maximum 0.15%), fresh order-book data, and candle integrity remain execution/data-quality safeguards.
- `src/toobit/scan.py` enriches qualified signals with best-effort funding, global long/short ratio, aggressive buyer/seller quote flow from recent trades, and sampled 5m/15m Open Interest changes. These analytics only adjust candidate ranking by at most +/-5%; missing analytics or OI warm-up never veto a signal. OI samples persist between scheduled runs through the `.state/open_interest.json` workflow artifact.
- The scanner remains read-only. The gated entry cycle selects the highest-ranked candidate and allows up to five account-wide open positions, blocking further entries at that limit. It attempts at most one new entry per five-minute cycle.
- The 20-trades-per-week objective is a monitoring target, not a quota or guarantee. No trade is forced when the market offers no qualifying setup; actual filled entries can be lower because IOC limits may not fill and the account may already have five open positions. Measure candidate counts, IOC fill rates, and closed positions over several weeks before judging whether the target is met.

## Live leverage API integration

- `GET /api/v1/exchangeInfo`: validates the contract and its current trading status.
- `GET /api/v1/futures/riskLimits?symbol=...`: reads current per-contract risk tiers and `maxLeverage` values.
- `POST /api/v2/futures/leverage`: sets leverage for one contract using a signed HMAC-SHA256 request.
- The client checks Toobit response fields before reporting that leverage was changed.
- `get_leverage_tiers(symbol, mark_price)` converts the exchange risk brackets into quote-notional tiers using the contract multiplier and current Mark Price. The documented `riskLimits.quantity` is treated as a contract-count cap; this unit interpretation must be confirmed against the live contract's returned risk tiers before enabling any order workflow.
- `src/toobit/sizing.py` calculates a risk-budgeted quantity, margin and leverage. Leverage is selected from the applicable exchange risk tier, with a bot policy range of 10x to 30x (never above 30x); quantity is rounded to exchange precision and LOT_SIZE increments. The sizing calculation retains a conservative -32% loss-budget proxy; this is not an exchange stop-loss and does not limit actual downside.
- `build_position_plan(...)` is read-only: it fetches the live Mark Price, USDT available Futures balance, contract multiplier, quantity filters and current risk tiers. It does not set leverage or place orders.
- `configure_leverage_for_plan(...)` is a separate account mutation. It refuses to run if the contract has an open position or is not already in ISOLATED mode, rechecks the current tier, applies the plan leverage, then reads account leverage back to confirm it.
- Missing, malformed, non-contiguous or unmatched risk-tier data fails closed.

**Important:** Leverage selection is size-aware and is based on the planned quote notional. For each position, the bot selects the highest leverage permitted by that exact Toobit risk tier, capped at 30x. If Toobit permits less than 10x for the planned notional, the bot skips the trade rather than attempting to force an unsupported 10x setting. The plan caps allocated margin at both the requested risk budget divided by the 32% sizing-loss proxy and the configured fraction of available Futures margin. Fees, funding, slippage, maintenance margin and liquidation distance are not included in the conservative sizing budget; additional safety buffers and a liquidation-distance check are still required before live order execution. The legacy `set_max_leverage(symbol)` helper is capped too, but is not suitable for sizing a position and must not be used by a strategy runner.

## Exit policy: fixed -32% stop-loss and +100% take-profit

The strategy expresses ROI as a percentage of the margin allocated to each position, not as the underlying asset's raw price change.

- Every bot-opened position receives both a full-position stop-loss at **-32% margin ROI** and a full-position take-profit at **+100% margin ROI**.
- Both exits use Toobit's **MARK_PRICE** trigger and are submitted together through the Set Trading Stop endpoint. The bot reads back the exchange's active TP/SL orders and requires exactly one verified full-position stop and one verified full-position target.
- Prices are calculated from the actual exchange-reported entry price and effective leverage, then rounded away from entry to a valid contract tick.
- If either exit cannot be confirmed, the entry flow attempts an emergency close and reconciles the position; it does not silently leave a bot position without both intended exit orders.
- The scheduled position manager reconciles both exits for every persisted bot-managed position. Existing bot positions with the former +32% TP-only policy are updated to -32% SL / +100% TP on the next successful manager cycle. Untracked positions (such as exchange bonuses or manually opened positions) are reported and left untouched.

**Risk note:** -32% and +100% are margin-ROI thresholds, not raw price percentages. At 10x leverage they correspond approximately to a 3.2% adverse price move for the stop and a 10% favorable move for the target; at 30x they correspond to about 1.07% and 3.33%, respectively. Stop triggers are not guaranteed execution prices: gaps, slippage, fees, funding, exchange outages or liquidation mechanics can make the realized loss differ from -32% ROI.

`src/toobit/risk.py` provides the linear-contract ROI-to-price calculation. The paired exchange-side exits are submitted through Toobit's `POST /api/v1/futures/position/trading-stop` and verified against open TP/SL orders.

## Live execution safeguards and status

A gated five-minute signal-to-entry cycle is implemented in `scripts/run_entry_cycle.py` and `.github/workflows/toobit-auto-entry.yml`. It is preview-only unless both `TOOBIT_AUTO_ENTRY_ENABLED` and `TOOBIT_LIVE_TRADING_ENABLED` are set to `true`; this workflow selects only the strongest candidate and refuses a new entry once five account-wide positions are already open. Live sizing uses a 2.00 USDT target and hard maximum per-position margin, a 0.64 USDT initial stop-loss risk cap corresponding to -32% ROI on the 2.00 USDT target margin, and a 6.00 USDT all-in per-trade sizing-cost ceiling and a 12.00 USDT daily loss lock; calculated fees/slippage/funding remain explicitly reserved. Quantity is sized toward the target margin, rounded down to valid exchange steps, and may be lower when account allocation or contract tiers require it. The 20% available-margin allocation cap remains in force. The final signal direction is deliberately inverted before order submission (LONG signal -> SHORT order; SHORT signal -> LONG order). The LIMIT/IOC order preflight requires a fresh order book, at least 3× order-value depth, and no more than 0.30% slippage. Any non-zero fill is reconciled and must receive verified exchange-side MARK_PRICE -32% ROI stop-loss and +100% ROI take-profit orders together. The entry cycle also fetches account-derived UTC daily PnL before every live entry and blocks entries at the 12.00 USDT daily loss threshold; failure to fetch/validate that snapshot fails closed. The position-manager workflow has its own explicit enable gates. These controls have mocked test coverage, but that is not proof of correct live exchange behavior; liquidation-distance verification and a controlled live-position validation remain outstanding.

## Credentials

Set `TOOBIT_API_KEY` and `TOOBIT_API_SECRET` as environment variables or protected GitHub Actions secrets. Never put credentials in source code or chat. Create a key with Futures/Contracts permission and withdrawals disabled.

## Tests

Run from the repository root:

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```

The `Python tests` GitHub Actions workflow runs the unit-test suite on pushes to `main`, pull requests, and manual dispatch. A passing test run validates mocked logic only; it does not validate live exchange order behavior.

## Live trading status

The five-minute gated entry cycle, reversed-direction IOC order placement, immediate MARK_PRICE -32% stop-loss / +100% take-profit placement, persisted position state, and scheduled position manager are implemented in code. Whether live entry is actually enabled depends on the repository variables and protected API secrets; their current values were not inspected in this change. Unit and mocked integration tests cannot substitute for a carefully monitored live-position validation. Do not weaken the 6.00 USDT all-in per-trade sizing-cost cap, 2.00 USDT target/maximum position-margin cap, 0.64 USDT initial stop-loss sizing budget, 12.00 USDT daily loss limit, account-wide maximum-five-open-positions invariant, isolated-margin requirement, 0.30% IOC slippage cap, 3× depth requirement, or exchange-side MARK_PRICE dual-exit verification merely to hit a weekly trade-count target.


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
sizing-budget proxy, 6.00 USDT all-in risk ceiling, LIMIT/IOC slippage and depth
preflight, and verified exchange-side MARK_PRICE take-profit placement. If any
mandatory check fails, no order is sent. The cycle attempts at most one entry
order per workflow run.
The workflow's scheduled runs always set this test flag to false.

A successful fill is handed to the existing position-state and position-manager
flow and is managed under the normal fixed +32% ROI take-profit with no stop-loss. The manual
workflow must be dispatched only once for the requested test; do not click
Run workflow a second time if the first run's outcome is delayed or ambiguous.
Reconcile the Toobit account and workflow logs first.
