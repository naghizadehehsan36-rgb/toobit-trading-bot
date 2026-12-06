# Toobit Trading Bot

A Python trading bot for Toobit USDT-M perpetual futures. Live execution is gated by repository variables and API credentials. A successful CI run is not evidence that a live order was placed.

## Current strategy

The built-in strategy is `supertrend_bollinger`, matching the completed Toobit backtest implementation:

- Universe: BTC, DOGE, ETH, HYPE, LINK, SOL, SUI, VVV, XPL, XRP and ZEC USDT-M linear contracts.
- Signal timeframe: completed UTC daily bars paired from 12-hour candles (12:00–12:00 UTC).
- Long entry: Supertrend(10, 3) bullish, close above Bollinger middle SMA(20), and SMA(TR, 7) / SMA(TR, 21) > 0.85.
- Exit: close when any long-entry condition is no longer true.
- Shorts are disabled.
- Portfolio policy: equal weight among active signals, maximum 20% per symbol, maximum 1x account-wide gross exposure, isolated 1x positions.
- No fixed stop-loss, take-profit or trailing stop is part of this exact research strategy. Do not add one without treating it as a strategy change and re-testing it.

The five-minute workflow cadence does not make the signal a five-minute strategy: entries are evaluated once for each newly completed daily session.

## Strategy extension architecture

Portfolio execution is dispatched through `src/toobit/strategies/registry.py`. Each strategy registers a stable `strategy_id` and an executor with this contract:

```python
executor(
    client,
    *,
    allow_entries: bool,
    allow_exits: bool,
) -> dict
```

A new strategy should:

1. Add a module under `src/toobit/strategies/`.
2. Implement an executor that returns the standard report keys used by the workflow (`opened_positions`, `closed_positions`, `rebalanced_positions`, `not_traded_opportunities`, `mode`, and `strategy_id`).
3. Register it with `register_strategy("my_strategy", execute)`.
4. Import that module from `load_builtin_strategies()` in `src/toobit/strategies/__init__.py`.
5. Add isolated tests for signal calculation, sizing, order execution, state recovery, exits, and failure/duplicate-order behavior.

Select the registered strategy with the GitHub Actions repository variable `TOOBIT_STRATEGY_ID`. If it is unset, the bot defaults to `supertrend_bollinger`. Each non-default strategy receives a separate state file under `.state/strategies/<strategy_id>.json`; the current strategy retains its existing state path for continuity.

**Important current limitation:** this is a strategy plug-in/dispatch foundation, not yet a multi-strategy portfolio allocator. One strategy ID is selected for each workflow cycle. Do not run multiple strategies concurrently on the same account until a shared account-wide risk allocator, strategy-specific position ownership, and cross-strategy exposure tests are implemented. The current built-in executor enforces its own 1x account-wide ceiling.

## Telegram notifications

The auto-entry workflow invokes `scripts/send_entry_notification.py` after the portfolio report is produced. It sends a message when a filled entry, confirmed close, or rebalance appears in the report. The entry message explicitly labels a new position as **NEW POSITION CONFIRMED**.

Required GitHub Actions secrets:

- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`

The workflow passes both secrets to the notification step. The script logs `sent`, `skipped`, or `failed`; skipped/failed delivery is also emitted as a GitHub Actions warning. A successful code path cannot prove the secrets are populated or that a real Telegram chat receives messages. Verify delivery by checking the workflow log for `"status": "sent"` and, ideally, performing a controlled test message before relying on alerts.

Position-manager exit notifications are sent from `scripts/manage_position_once.py` after exchange-confirmed closes. Telegram delivery is best-effort and does not interrupt risk management.

## Workflows and safety

- `.github/workflows/toobit-auto-entry.yml`: scheduled every five minutes and manually dispatchable. Live order mutations require both `TOOBIT_AUTO_ENTRY_ENABLED=true` and `TOOBIT_LIVE_TRADING_ENABLED=true`.
- `.github/workflows/toobit-position-manager.yml`: scheduled position reconciliation. It requires `TOOBIT_POSITION_MANAGER_ENABLED=true` and `TOOBIT_LIVE_TRADING_ENABLED=true`.
- Both workflows share the account-state concurrency group and persist state artifacts.
- Existing legacy positions are not silently adopted by the current daily strategy.
- The current portfolio cycle counts manual/untracked positions toward account gross exposure but does not manage them.

## Maintenance and cleanup policy

Compatibility modules and exchange-data helpers are retained when their removal could break older imports or future strategies. Remove code only after repository-wide reference checks and tests prove it is unreachable; deleting code merely because the current strategy does not call it can break future strategy adapters.
