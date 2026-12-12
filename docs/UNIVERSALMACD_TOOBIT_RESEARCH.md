

## External archive/vendor investigation (2026-12-12)

The official Toobit USDT-M market-data documentation confirms the public last-price Kline endpoint `GET /quote/v1/klines` accepts `startTime`, `endTime`, and up to 1,000 candles per request. It separately documents futures mark-price and index-price Kline endpoints. The documentation does not promise a historical retention period. Our actual historical-window probes returned no candles for the four tested dates, so the documented query parameters alone do not establish six-month availability.

External provider checks:
- Tardis.dev's published supported-exchange list does not include Toobit, so it is not a source for a verified Toobit-native futures archive.
- Soritrading publicly describes a Toobit candle store with 11 spot symbols and 1m/5m/15m/1h/4h/1d bars (earliest reported data 2021-12-05). It explicitly lists Toobit Spot as the supported market, not USDT-M perpetual futures. This is a possible spot-only research dataset, but it must not be substituted for futures candles.
- Toobit's CSV export announcement covers account order/trade history and funding/order download workflows, not public historical OHLCV candle archives.

Conclusion: no verified public six-month Toobit USDT-M 5m archive has been found in this investigation. The remaining credible route is a direct Toobit support/data request for historical USDT-M perpetual Kline exports (BTC first, then the other contracts), or a user-approved change of research scope to Toobit Spot data. Do not claim a six-month futures backtest until the source and coverage are validated.
