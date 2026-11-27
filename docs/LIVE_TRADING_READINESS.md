# Live Trading Readiness

## Current operational mode

The market scanner remains **READ_ONLY**. It must not submit entry orders.
No live entry-order endpoint or automatic execution loop is enabled.

## Implemented safety building blocks

- Open Interest sampling and persistent state artifact.
- Decimal-based order-book sweep estimate for LONG asks / SHORT bids.
- Preflight rejection when visible same-side depth is below 3x order notional.
- Preflight rejection when simulated VWAP or worst consumed level exceeds 0.30% slippage.
- Cost-budget calculation for entry/exit fees, both slippage legs, and an explicit funding-period reserve.
- Cost-aware position sizing constrained by the total planned loss budget.
- UTC daily PnL accounting primitives and a Toobit snapshot reader for realized PnL, fees, funding flows, and open unrealized PnL.
- Persistent position peak-ROI / trailing-stop state.
- Emergency flash-close helper that reconciles the exchange position until flat or times out.
- Unit tests for these pure calculations and selected client safeguards.

## Mandatory blockers before enabling live entries

1. **The selected MARKET order cannot enforce a hard 0.30% slippage ceiling.** The documented Toobit V2 MARKET order has no maximum-slippage or limit-price parameter. A pre-trade order-book simulation is only an estimate; the book can move between check and fill. A marketable LIMIT + IOC order with a price cap can enforce a maximum submitted price, but it is not the originally selected MARKET order. This needs explicit strategy approval.
2. **Funding is not bounded for an indefinitely held position.** Cost-aware sizing reserves an explicit number of funding periods at the current rate. Future rates can change; a 0.25 USDT loss cap cannot be guaranteed for an unbounded holding period.
3. **Risk-tier quantity units and resulting notional boundaries must be validated against current live exchange responses before relying on leverage sizing.** Documentation lists tier quantity but does not explicitly define its unit in the risk-limit table.
4. **Partial-fill lifecycle is not integrated.** Entry remainder cancellation, final fill reconciliation, stop coverage for actual filled quantity, and recovery after ambiguous API timeouts still need an end-to-end state machine.
5. **Daily-loss enforcement is not wired into execution.** The snapshot and UTC accounting primitives exist, but the scanner does not yet stop entries, preserve the protective stop, close the position, and confirm flat status when the 1.25 USDT daily threshold is reached.
6. **Peak-ROI persistence is not wired into a live position manager.** The state helper exists, but exchange-side stop updates and read-back verification at each 64-point milestone are not orchestrated.
7. **Emergency close is a helper, not a tested recovery workflow.** Toobit's flash-close endpoint cancels pending orders for the position before market-closing; that behavior must be reconciled with the required protective-stop lifecycle and tested.
8. **No live-position end-to-end validation has been performed.** Stop creation, MARK_PRICE trigger, exact full-position coverage, trailing amendments, emergency recovery, and API outage behavior remain unverified on the exchange.
9. **The new GitHub Actions unit-test run must be inspected and pass.** A successful read-only scan does not prove unit tests passed.

## Safety rule

Until every blocker above is resolved and verified, keep the bot in READ_ONLY mode. Missing, stale, ambiguous, or inconsistent data must reject an entry rather than be estimated.
