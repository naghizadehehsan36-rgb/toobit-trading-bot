# Live Trading Readiness

## Current operational mode

The market scanner remains **READ_ONLY**. It must not submit entry orders. A guarded IOC submission primitive exists in the API client, but no automatic execution loop calls it.

## Implemented safety building blocks

- Open Interest sampling and persistent state artifact.
- Decimal-based order-book sweep estimate for LONG asks / SHORT bids.
- Preflight rejection when visible same-side depth is below 3x order notional.
- Preflight rejection when simulated VWAP or worst consumed level exceeds 0.30% slippage.
- Tick-aware marketable LIMIT price-cap construction: LONG rounds down from best Ask × 1.003; SHORT rounds up from best Bid × 0.997.
- Signed Toobit Futures V2 JSON order request using query-string + exact compact JSON-body HMAC.
- IOC-only order submission primitive with account-wide position/order preflight, isolated-margin requirement, current PRICE_FILTER/LOT_SIZE checks, measured live order-book REST round-trip latency <= 2 seconds, client-order-ID reconciliation, no blind retry on ambiguous network outcomes, IOC remainder cancellation/reconciliation, and final fill/average-price validation.
- Guarded IOC entry-and-protection wrapper: reconciles the actual exchange position, computes the initial -32% margin-ROI stop from actual average entry and leverage, installs a Mark Price stop, verifies it, and attempts emergency close if stop setup/verification fails.
- Cost-budget calculation for entry/exit fees, both slippage legs, and an explicit funding-period reserve.
- Cost-aware position sizing constrained by the total planned loss budget.
- UTC daily PnL accounting primitives and a Toobit snapshot reader for realized PnL, fees, funding flows, and open unrealized PnL.
- Persistent position peak-ROI / trailing-stop state.
- Emergency flash-close helper that reconciles the exchange position until flat or times out.
- Unit tests for these pure calculations and selected client safeguards.

## Mandatory blockers before enabling live entries

1. **IOC price-cap primitive is implemented, but is not yet connected to a production execution manager.** Toobit V2 supports LIMIT + IOC. The submitted limit price caps the worst executable price at 0.30% from the best quote from a just-fetched order-book response; this is a submitted price ceiling/floor, not a guarantee of fill or loss. The client itself fetches the order book immediately before submission and rejects a REST round-trip above 2 seconds. The response's `t` field is matching time, not a guaranteed snapshot timestamp; REST latency is therefore a freshness proxy, not proof of exchange snapshot age.
2. **Funding is not bounded for an indefinitely held position.** Cost-aware sizing reserves an explicit number of funding periods at the current rate. Future rates can change; a 0.25 USDT loss cap cannot be guaranteed for an unbounded holding period.
3. **Risk-tier quantity units and resulting notional boundaries must be validated against current live exchange responses before relying on leverage sizing.** Documentation lists tier quantity but does not explicitly define its unit in the risk-limit table.
4. **Entry protection wrapper exists but is not connected to a continuously running execution manager.** The wrapper reconciles the exchange position after full or partial IOC fills and attempts to verify a Mark Price stop for the actual position quantity; if that fails it attempts emergency close. This path has unit tests only and has not been validated against a live exchange position. Persistent state, restart recovery, and ongoing stop management remain outstanding.
5. **Daily-loss enforcement is not wired into execution.** The snapshot and UTC accounting primitives exist, but the scanner does not yet stop entries, preserve the protective stop, close the position, and confirm flat status when the 1.25 USDT daily threshold is reached.
6. **Peak-ROI persistence is not wired into a live position manager.** The state helper exists, but exchange-side stop updates and read-back verification at each 64-point milestone are not orchestrated. The initial stop is the only stop update in the new wrapper.
7. **Emergency close is a helper, not a tested recovery workflow.** Toobit's flash-close endpoint cancels pending orders for the position before market-closing; that behavior must be reconciled with the required protective-stop lifecycle and tested.
8. **No live-position end-to-end validation has been performed.** Stop creation, MARK_PRICE trigger, exact full-position coverage, trailing amendments, emergency recovery, and API outage behavior remain unverified on the exchange.
9. **The new GitHub Actions unit-test run must be inspected and pass.** A successful read-only scan does not prove unit tests passed.
10. **Live entry remains disabled by default.** `place_ioc_limit_order` additionally requires `TOOBIT_LIVE_TRADING_ENABLED=true` and an explicit `allow_live_order=True` call. The scanner does not call this method and no workflow enables the flag.

## Safety rule

Until every blocker above is resolved and verified, keep the bot in READ_ONLY mode. Missing, stale, ambiguous, or inconsistent data must reject an entry rather than be estimated.

## Position manager and daily-loss guard (implemented, not live-validated)

- `src/toobit/position_manager.py` reconciles the single isolated exchange position, computes margin ROI from Toobit's `unrealizedPnL / margin`, advances the persisted peak only upward, and amends the exchange-side stop only when the next 64-percentage-point ROI milestone is reached.
- Stop prices are rounded conservatively to the current tick size, checked against current Mark Price, submitted with `MARK_PRICE`, and accepted only after the existing stop read-back verifies full-position coverage.
- The position manager persists daily account PnL/fees/funding state in UTC and blocks new entries when net daily loss reaches 1.25 USDT.
- `place_ioc_limit_order` independently refreshes the account-wide daily risk snapshot immediately before entry preparation and rejects new entries at the daily threshold. Missing or partial account history fails closed.
- On a daily-loss breach, the manager preserves the existing protective stop and reports that a controlled close is required. It deliberately does not call Toobit's flashClose because that endpoint cancels pending position orders before market-closing; using it here could remove the stop before closure is confirmed. A stop-preserving reduce-only close workflow remains a blocker.
- The manager requires a valid persisted position state. If state is missing, mismatched, or exchange data is incomplete, it refuses to alter the stop and requires manual reconciliation.

## Remaining blockers

1. Implement and test a stop-preserving reduce-only close workflow for daily-loss breach and emergency recovery.
2. Add a scheduled runner/heartbeat that calls `manage_position_once` reliably while a position is open, with restart recovery and alerting.
3. Validate stop replacement semantics, exact coverage, partial fills, and close-order behavior against a controlled exchange account before enabling live execution.
4. Run the complete GitHub Actions unit-test workflow and inspect its logs; repository writes alone do not establish that tests pass.
5. Resolve remaining Funding horizon and risk-tier quantity-unit validation before any live enablement.

Live entry remains disabled by default. No real order was submitted during these changes.


### Implementation refinement — actual margin ROI and stop monotonicity

The initial and trailing stop-price conversions now use effective leverage derived from the exchange's live `positionValue / margin` fields. This keeps the ROI-to-price conversion aligned with allocated isolated margin rather than assuming the configured leverage is always the actual margin ratio. Before amending a trailing stop, the manager also requires exactly one active Mark Price stop and refuses to replace a more protective existing stop with a looser one.


## Emergency close and scheduled position manager (implemented, not live-validated)

- Daily-loss breach now invokes `close_position_with_ioc_and_preserve_stop`: it uses documented V1 close-side semantics (`SELL_CLOSE` for LONG, `BUY_CLOSE` for SHORT), a marketable LIMIT + IOC order, a 0.30% price cap, fresh depth, and the exchange's actual available quantity.
- The close routine requires exactly one active full-coverage Mark Price stop before each IOC attempt. It does not cancel that stop while any position remains. It only cancels the obsolete stop after the exchange confirms the position is flat, and verifies cancellation.
- If the IOC partially fills or cannot be reconciled after an ambiguous timeout, the routine fails closed and leaves the protective stop in place. It does not blindly retry an ambiguous request.
- The position manager now checks the stop's existence, trigger source, and full-position coverage every cycle; persists every new Peak ROI (not only 64-point milestones); and repairs an exchange stop that is looser than the stop implied by persisted ROI state. Stop trigger rounding is toward tighter protection.
- Added `.github/workflows/toobit-position-manager.yml`, a serialized five-minute manager heartbeat with artifact-based state restoration. It is skipped unless both repository variables `TOOBIT_POSITION_MANAGER_ENABLED` and `TOOBIT_LIVE_TRADING_ENABLED` are exactly `true`.
- The workflow requires repository Actions secrets `TOOBIT_API_KEY` and `TOOBIT_API_SECRET`. Do not put credentials in code, logs, workflow YAML, or chat. The variables and secrets have not been inspected or configured from this integration.
- Added `scripts/manage_position_once.py`, `scripts/find_previous_position_artifact.py`, and `tests/test_emergency_close.py`.
- Added `.github/workflows/toobit-tests.yml` to run the full standard-library unittest suite on pushes and pull requests.

## Live-trading blockers that remain

1. The scanner remains READ_ONLY and is not wired to an automated signal-to-sizing-to-entry-to-protection execution pipeline. No workflow in this repository currently sends an entry order from a detected signal.
2. The cost-aware sizing, live commission/funding horizon assumptions, and risk-tier quantity-unit validation have not been fully integrated and exchange-validated end-to-end.
3. The new emergency-close, manager heartbeat, artifact restore, and all unit tests have not yet been observed passing in GitHub Actions.
4. GitHub Actions cron is not a guaranteed real-time process. Exchange-side Mark Price stop remains the primary protection; the five-minute manager is only a supervisory layer.
5. Toobit has no dedicated external Futures testnet. Live mutation behavior must be verified with a deliberately tiny, explicitly approved account test after all CI and configuration checks.

Live entry remains disabled by default. The position-manager workflow is opt-in and skipped unless both repository variables are explicitly enabled. No live order has been submitted by these changes.


## Signal-to-entry pipeline (gated, not enabled)

- Added `scripts/run_entry_cycle.py` and `.github/workflows/toobit-auto-entry.yml`.
- The cycle runs the existing validated market scan, selects only its single highest-ranked candidate, checks signal age and the account-wide one-position rule, obtains current contract rules, isolated Futures balance, leverage tiers, actual account taker fees, and the current Funding rate/period.
- It computes a cost-aware position plan against the 0.25 USDT planned-loss budget, including both fee legs, 0.30% slippage reserve per leg, and three current Funding periods.
- In explicitly enabled mode it configures/read-backs plan leverage, then invokes the existing IOC entry-and-protection wrapper. That wrapper reconciles actual fill and installs/read-backs a full-position Mark Price stop.
- Workflow is scheduled every five minutes and can be manually dispatched. It is **preview-only by default**; it only attempts live execution when both repository variables `TOOBIT_AUTO_ENTRY_ENABLED` and `TOOBIT_LIVE_TRADING_ENABLED` are exactly `true`. API credentials are supplied only through Actions secrets.
- Added gated-entry tests: disabled gates never call leverage configuration or entry; no signal never calls execution.

**Still not approved for unattended live use:** Funding reserve is finite (3 periods), exchange risk-tier quantity units require live confirmation, actual exchange entry/stop behavior has not been validated with a tiny controlled trade, and GitHub Actions scheduled runs are not a real-time execution service. Keep both repository variables unset/false until these validation steps and explicit live-entry approval are completed.