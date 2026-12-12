

## Soritrading spot-data route — execution/access status (2026-12-12)

Soritrading's public Toobit page advertises an internal candle store for 11 Toobit Spot symbols, including 5m bars, with latest data reported as 2026-12-01. The page describes backtests as running on an agent installed on the user's own PC/server and using that agent's local candle store. The public documentation reviewed does not expose a raw CSV download URL or an unauthenticated historical-candle API that this repository can call. Therefore the dataset cannot be pulled into this GitHub Actions research workflow from public endpoints alone.

This path is spot-only. It is not a valid proxy for Toobit USDT-M perpetual execution: funding, contract market microstructure, and futures price series differ. A spot backtest may still be run as a clearly separate exploratory experiment, but it must be labelled Toobit Spot and must not be used to approve the futures deployment.

No Soritrading account was created, no API key was requested or connected, no paid plan was purchased, and no live trading was enabled. To run the provider's own backtest, the user must install/start its local agent and select Toobit Spot + 5m. To reproduce the experiment in this repository, Soritrading must provide a documented export/API for the exact candle files (or the user must export the resulting data from its agent, if supported). Until then, no spot CSV has been obtained and no spot backtest metrics are claimed.
