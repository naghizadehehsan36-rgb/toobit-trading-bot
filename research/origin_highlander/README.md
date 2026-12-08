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


## Stage 2: Origin First Touch reconstruction and CatBoost

`run_oft_research.py` reconstructs the Highlander level state machine and the
Origin First Touch event stream for SOLUSDT 1h. It then applies the published
OFT trade mechanics (1.5 ATR stop beyond the origin level, 2R target, 96-bar
maximum holding period, and 0.04R fixed cost assumption).

The 4h SOL and BTC trend features are aligned only after the relevant 4h candle
has fully closed. This deliberately prevents the look-ahead that can arise when
4h candle-open timestamps are treated as if their close were already known.

CatBoost uses chronological 60% train / 20% validation / 20% untouched test
partitions. Validation is used for early stopping; all final performance
metrics are calculated on the final 20% only. The upstream pretrained model
weights and original OFT CSV were not present in the upstream repository, so
the generated CatBoost models are new Toobit-trained models, not the author's
original weights.

The original OFT backtest is single-symbol SOL. Accordingly, the first
reconstruction evaluates SOL only; it does not claim that the 14-symbol live
scanner has been validated. Portfolio concurrency, overlapping position
constraints, and actual exchange execution costs are not simulated.
