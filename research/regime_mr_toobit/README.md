# Regime-aware mean reversion — Toobit research

This isolated experiment ports the QUANTLAB T13/T34 mean-reversion candidate to public Toobit 1h linear USDT perpetual OHLCV.

## Strategy port
- Family-A setup: `BBW_STRICT + RV_LO + DST_NR + PRG_VH` with the green-candle / relative-volume entry gate.
- 1h candles; thresholds recalibrated from the prior 500 bars every 168 bars.
- Long-only; entry at signal close; 1 ATR stop and 1.5 ATR target.
- SVM RBF classifier, 14 source features, q=0.65.
- Adaptive VolCeil: keep if ATR rank <=70 OR absolute EMA200 distance <=2%.
- Chronological 70/30 split; training labels are purged unless their trades closed before the test boundary.
- The SVM probability cutoff is learned from training predictions only, not from future test outcomes.

## Costs
- Taker fee 0.05% per side.
- Additional slippage 0.045% per side.
- Funding and historical order-book fills are unavailable and excluded.
- OHLC execution uses TP-before-SL if both levels are crossed in one candle; this is optimistic and disclosed.

## Critical limitation
The preceding Toobit data-availability audit found only about 3,500 hourly bars per source asset (roughly 146 days). This is insufficient to reproduce the source study's 2024/2025/2026 walk-forward. The current run is exploratory only; it cannot establish multi-year robustness or support live deployment. Only the eight source assets are tested, all currently active, so survivorship bias remains.

This workflow is read-only. It does not import live trading code, credentials, account endpoints, or order endpoints and does not change the live strategy registry.
