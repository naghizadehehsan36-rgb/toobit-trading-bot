# Toobit Trading Bot

A Python trading bot project for Toobit USDT-M perpetual futures.

## Leverage policy

- Determine leverage independently for each futures contract.
- Refresh the contract current leverage/position-risk brackets from Toobit before sizing or opening a position.
- Select the maximum leverage tier that applies to the proposed position notional, not a hard-coded coin-wide number.
- If current tier data is missing, stale, overlapping, or does not cover the proposed notional, fail closed and do not place the order.
- Confirm the leverage change through the exchange response before any order is submitted.
- Re-check the tier whenever position notional changes; exchange limits can change over time.

The initial leverage selector is an isolated, testable component. It expects the exchange adapter to normalize live Toobit tier data into LeverageTier records. It does not guess tier limits or submit orders.

## Risk and live-trading safeguards

This project is intended for real Futures testing with very small amounts, as requested. Live order execution must remain disabled until the API adapter, tier retrieval, sizing, stop-loss handling, and risk limits have been tested.

- Use Isolated margin where supported.
- Never enable withdrawals on the API key.
- Keep API credentials in environment variables; never commit keys or .env files.
- Enforce a maximum loss per trade and per day independently of leverage.
- Reject an order if stop-loss or risk checks fail.
- Start with the smallest permitted order size. High leverage can cause rapid liquidation and does not reduce the underlying position risk.

## Tests

Run from the repository root:

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```
