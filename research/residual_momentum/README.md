# Residual Cross-Sectional Momentum — Toobit Research

Isolated, read-only research track for the published strategy:
https://github.com/FionaNi-DS/crypto-residual-momentum

## Source specification captured from the public notebooks

- Eight source assets: ADA, BNB, BTC, DOGE, ETH, LINK, LTC, XRP.
- Hourly simple returns and an equal-weight crypto market factor.
- Rolling market beta: 720 hourly observations; final OOS notebook uses a 95% minimum coverage (684).
- Residual return: asset return minus rolling beta times market return.
- Signal: rolling sum of residual returns over 336 hours (14 days), with 95% minimum coverage (319).
- Rebalance every 168 hours (7 days).
- Long the top two and short the bottom two; 25% notional per asset, dollar-neutral.
- Transaction cost: 7 bps times portfolio turnover.
- Source development period: 2020–2023; claimed untouched OOS: 2024–2025.

## Current stage

The first action is only a Toobit public-data availability audit. It downloads hourly OHLCV for the eight source assets and records actual listing/coverage dates, gaps, and API errors. It does not calculate strategy returns, use credentials, read account balances, or place orders.

## Important reproducibility caveats

The source repository does not include its cleaned hourly input dataset; only the weekly OOS net-return series is included. The source notebooks contain some inconsistent intermediate beta/signal minimum-observation settings, so the final OOS notebook's 95% coverage rule is the locked reference for our reconstruction. The source's 7 bps turnover cost is not automatically transferable to Toobit perpetuals; fees, slippage, funding, contract rules, and short availability must be modeled separately.

Do not tune parameters on the source's 2024–2025 period and then call that period untouched OOS. A Toobit replication must report its own chronological train/validation/test splits and disclose universe survivorship.
