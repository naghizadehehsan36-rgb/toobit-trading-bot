# Origin / Highlander research (isolated)

This directory is research-only. It is not imported by the live trading application.

## Stage 1: historical Toobit data acquisition

`collect_toobit_ohlcv.py` downloads public OHLCV candles for the upstream strategy's
symbol universe at 1h and 4h intervals. It uses only Toobit's public market-data
endpoint and does not read secrets or submit orders.

The GitHub Actions workflow `.github/workflows/origin-highlander-data.yml`
runs on pushes to this research branch and can also be started manually. It uploads
the downloaded CSV files and a manifest as an artifact.

The manifest records the requested time range, actual row counts, pagination,
missing-candle gaps, and per-symbol failures. A run is considered complete only
when every requested symbol/interval dataset was retrieved.

## Important scope boundary

This is data acquisition only. It does not claim to reproduce the upstream
CatBoost feature engineering, labels, Highlander state machine, fills, fees,
funding, or stop execution. Training and a valid out-of-sample backtest must not
be reported until those components have been independently reconstructed and
tested against the upstream implementation.
