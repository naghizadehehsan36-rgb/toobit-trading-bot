# Isolated Toobit research environment

This research area is deliberately separate from production trading.

## Workflow

Run **Actions → Toobit historical research data (read-only) → Run workflow**.
It fetches public Toobit USDT-M Futures 1h candles (paginated in batches of 1,000)
and historical funding records, then uploads CSV files and a JSON coverage manifest.

## Safety boundary

- Manual dispatch only; no schedule.
- No Toobit API secrets or account endpoints.
- No order, leverage, position, or account-setting operations.
- Does not import or call the production bot's execution code.
- Does not alter the active strategy registry or any live workflow.
- Research artifacts are retained for 30 days.

## Backtest status and caveats

This first stage is a data-acquisition and coverage-validation workflow, **not yet a
strategy backtest**. It intentionally does not publish performance metrics until the
data coverage and exact execution assumptions have been verified.

The public source strategy B_balanced_3x is documented as a 4h RSI(20) regime gate
with 1h hybrid pullback/breakout entries, alpha close-stop, catastrophe wick-stop,
and a 24-bar time limit. Its upstream runner contains implementation details that
must be ported and independently tested before claiming a faithful Toobit reproduction.
Fees, slippage, funding settlement alignment, mark-vs-last price stop behavior,
and Toobit contract history all need explicit treatment.

Positioning-Based BTC is not reproducible from Toobit-only history because its
published inputs include Binance top-trader long/short history and long-range
positioning/OI series not exposed by the documented Toobit public API. The workflow
must report this as unavailable rather than substitute a different signal.

## Files

- `scripts/research/collect_toobit_history.py`: read-only data collector.
- `.github/workflows/toobit-historical-research.yml`: manually triggered workflow.
- `research-data/`: generated at runtime; not committed.
