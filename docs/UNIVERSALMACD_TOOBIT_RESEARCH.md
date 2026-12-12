# UniversalMACD — Toobit 5m research

Isolated research workflow only. It does not import live trading code, read API secrets, or place orders.

## Method
- Reads active USDT-M perpetual symbols from public Toobit exchange metadata.
- Paginates public 5-minute klines from the requested UTC start date.
- Saves raw OHLCV CSVs, coverage and gap counts, trade log, and JSON metrics.
- Compares upstream defaults with a corrected sell interval.
- Uses next-candle-open fills, 1x exposure, per-side fee and slippage, original ROI table and -31.8% stoploss.

## Source defect found
Upstream declares sell max = -0.02323 and sell min = -0.00707, then calls
`umacd.between(sell_umacd_min, sell_umacd_max)`. The lower bound is therefore
greater than the upper bound and the exit signal never occurs. The corrected
range is `between(-0.02323, -0.00707)`. Buy bounds are already ordered correctly.

## Limitations
- Source strategy is long-only with spot-style ROI/stoploss. Toobit USDT-M
  perpetual candles are used as a 1x price-series proxy.
- Funding payments are not included; report flags this explicitly.
- Default fee is 0.06% per side and slippage 0.05% per side; these are research
  assumptions, not a claim about a specific account's fee tier.
- If stoploss and ROI are both touched within one candle, stoploss is applied first.
- No hyperparameter optimization. Only the inverted sell bounds are corrected.

## Run
GitHub Actions → "UniversalMACD Toobit 5m research backtest" → Run workflow.
No API keys or secrets are required. The ZIP artifact contains datasets and reports.


## Coverage gate and current finding (2026-12-12)
The workflow probes four official Toobit public feeds: USDT-M last price, spot last
price, futures mark price, and futures index price. It also requests one-day historical
windows ending on 2026-06-12, 2026-08-12, 2026-10-12, and 2026-11-12.

The first-page six-month probes returned recent data rather than the requested start.
All 16 exact historical-window probes (4 feeds × 4 dates) returned zero rows. The
USDT-M 5m collector consequently retrieved 3,499 candles per contract, covering only
2026-11-30 03:00 UTC through 2026-12-12 06:30 UTC. There are no gaps in that short
window, but it is not six months of history.

The report therefore sets both `coverage_complete_for_requested_range` and
`backtest_valid_for_full_period_decision` to false. The 12-day metrics are exploratory
only and must not be used to approve or deploy UniversalMACD. Do not silently substitute
1h/12h candles because that changes the tested strategy timeframe. A genuine six-month
5m Toobit dataset (for example, an exchange-provided historical export) is still required.


## Alternative data acquisition: official Toobit feed via TradingView

Toobit announced its USDT-M/USDC-M futures market-data integration with TradingView.
Search the TradingView symbol picker for the Toobit exchange's perpetual contract
(e.g. Toobit BTCUSDT perpetual, commonly displayed as `BTCUSDT.P`), and verify that
the exchange column says **Toobit** — not Binance, Bybit, or an index/aggregate feed.

TradingView's chart export saves the bars currently loaded on the chart. If the full
six-month range is not loaded, scroll/drag the chart to older dates, load the next
historical section, and export each section. Keep the 5-minute timeframe. Merge the
sections by appending rows; the importer sorts and removes duplicate timestamps, but
does not invent missing candles.

For each contract:
1. Open the Toobit perpetual symbol on TradingView and select **5 minutes**.
2. Load historical data back to 2026-06-12 (UTC) and through the latest complete candle.
3. Use the chart menu → **Download chart data**. If the chart only has part of the range,
   scroll further left and export the earlier segment too.
4. Combine the exported CSV sections into one CSV for that symbol.
5. Run the strict importer:

```bash
python scripts/research/import_tradingview_csv.py \
  --input data/research/tradingview/BTCUSDT.P.csv \
  --output artifacts/universalmacd/data/BTC-SWAP-USDT_5m.csv \
  --symbol BTC-SWAP-USDT --months 6
```

The importer emits a `.coverage.json` report and exits with an error if the requested
six-month window is incomplete or contains missing 5-minute bars. TradingView exports
do not include Toobit's taker-buy volume, trade count, or quote-volume fields; these
are set to zero and must not be used as if they were exchange-provided values.

Repeat for each desired Toobit perpetual. Start with BTC if acquiring all symbols is
too time-consuming. The resulting CSVs are a venue-specific chart-feed source, but
should still be cross-checked against Toobit candles at overlapping timestamps before
the backtest is accepted.
