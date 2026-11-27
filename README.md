# Toobit Trading Bot

A Python bot foundation for Toobit USDT-M perpetual futures.

## Live leverage API integration

- `GET /api/v1/exchangeInfo`: validates the contract and its current trading status.
- `GET /api/v1/futures/riskLimits?symbol=...`: reads current per-contract risk tiers and `maxLeverage` values.
- `POST /api/v2/futures/leverage`: sets leverage for one contract using a signed HMAC-SHA256 request.
- The client checks Toobit response fields before reporting that leverage was changed.
- Missing or malformed risk-tier data fails closed; the client never invents a leverage value.
- `set_max_leverage(symbol)` selects the highest `maxLeverage` in the live risk-tier response for that contract.

**Important:** Toobit risk limits are tiered. The highest leverage shown for a contract is not necessarily available at every position size. Larger exposure can require a lower leverage tier or cause an order to be rejected. The current client configures the contract-level maximum only; position-size-aware tier selection and order sizing must be completed before live order execution.

## Credentials

Set `TOOBIT_API_KEY` and `TOOBIT_API_SECRET` as environment variables. Never put credentials in source code, chat, or GitHub. Create a key with Futures trading permission only and withdrawals disabled. The leverage endpoint changes account configuration but this client does not submit orders.

## Tests

Run from the repository root:

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```

## Live trading status

Order placement is not implemented in this integration. Do not treat successful leverage configuration as readiness for live trading. Risk sizing, isolated-margin configuration, stop-loss coverage, and execution safeguards are still required.
