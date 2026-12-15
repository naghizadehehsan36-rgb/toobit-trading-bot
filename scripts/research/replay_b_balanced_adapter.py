#!/usr/bin/env python3
"""Replay B_BALANCED through the checked-in production runner, read-only.

Exports completed-trade net returns and exit-date realized daily returns.
It does not fabricate intratrade equity marks. Open trades at the end of the
sample are reported separately and are not counted as completed returns.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from toobit.b_balanced_3x import BBalancedRunner, MarketBar


def read_bars(path: Path) -> list[MarketBar]:
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    bars = []
    for row in rows:
        ts = datetime.fromtimestamp(int(row["open_time_ms"]) / 1000, timezone.utc)
        values = [float(row[k]) for k in ("open", "high", "low", "close", "volume")]
        if any(v <= 0 for v in values[:4]):
            raise ValueError(f"invalid OHLC at {ts.isoformat()}")
        bars.append(MarketBar(ts, *values))
    bars.sort(key=lambda x: x.timestamp)
    for left, right in zip(bars, bars[1:]):
        if int((right.timestamp-left.timestamp).total_seconds()) != 3600:
            raise ValueError("BTC hourly data has a gap; refusing to bridge it")
    if len(bars) < 250:
        raise ValueError(f"only {len(bars)} BTC hourly bars; at least 250 required")
    return bars


def read_funding(path: Path) -> dict[int, float]:
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8") as handle:
        rows = csv.DictReader(handle)
        return {int(r["settle_time_ms"]): float(r["settle_rate"]) for r in rows
                if r.get("settle_time_ms") and r.get("settle_rate")}


def replay(data_dir: Path, output_dir: Path) -> dict:
    bars = read_bars(data_dir / "toobit_1h_BTC.csv")
    funding = read_funding(data_dir / "toobit_funding_BTC.csv")
    runner = BBalancedRunner()
    runner.warmup(bars[:249])
    for bar in bars[249:]:
        rate = funding.get(int(bar.timestamp.timestamp() * 1000), 0.0)
        runner.tick(bar, rate)

    trades = []
    realized_by_day: dict[str, list[float]] = defaultdict(list)
    for trade in runner.trades:
        row = {
            "strategy": "B_BALANCED",
            "trade_id": trade.trade_id,
            "entry_time": trade.entry_fill_ts,
            "exit_time": trade.exit_fill_ts,
            "side": "LONG",
            "entry_type": trade.entry_type,
            "exit_reason": trade.exit_reason,
            "actual_frac": trade.actual_frac,
            "gross_return": trade.gross_pnl,
            "funding_return": trade.funding_pnl,
            "cost_return": trade.cost_pnl,
            "net_return": trade.net_pnl,
        }
        trades.append(row)
        day = datetime.fromisoformat(trade.exit_fill_ts).date().isoformat()
        realized_by_day[day].append(float(trade.net_pnl))

    first_day = bars[249].timestamp.date()
    last_day = bars[-1].timestamp.date()
    daily_rows = []
    day = first_day
    from datetime import timedelta
    while day <= last_day:
        vals = realized_by_day.get(day.isoformat(), [])
        daily_return = 1.0
        for value in vals:
            daily_return *= 1.0 + value
        daily_rows.append({
            "date": day.isoformat(),
            "strategy": "B_BALANCED",
            "net_return": daily_return - 1.0,
            "realized_trade_count": len(vals),
        })
        day += timedelta(days=1)

    output_dir.mkdir(parents=True, exist_ok=True)
    with (output_dir / "B_BALANCED_strategy_trades.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(trades[0]) if trades else
                                ["strategy", "trade_id", "entry_time", "exit_time", "side",
                                 "entry_type", "exit_reason", "actual_frac", "gross_return",
                                 "funding_return", "cost_return", "net_return"])
        writer.writeheader()
        writer.writerows(trades)
    with (output_dir / "B_BALANCED_strategy_daily_returns.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["date", "strategy", "net_return", "realized_trade_count"])
        writer.writeheader()
        writer.writerows(daily_rows)

    return {
        "strategy": "B_BALANCED",
        "source_engine": "toobit.b_balanced_3x.BBalancedRunner",
        "symbol": "BTC-SWAP-USDT",
        "timeframe": "1h",
        "data_start_utc": bars[0].timestamp.isoformat(),
        "data_end_utc": bars[-1].timestamp.isoformat(),
        "warmup_bars": 249,
        "processed_bars": len(bars) - 249,
        "completed_trades": len(trades),
        "open_position_at_end": runner.state.position_state in {"open", "pending_exit"},
        "funding_records_available": len(funding),
        "funding_matches": sum(1 for b in bars[249:] if int(b.timestamp.timestamp()*1000) in funding),
        "daily_return_method": "realized-only; trade net return booked on exit date; no synthetic daily mark-to-market",
        "limitations": [
            "Unrealized PnL and intratrade drawdown are not included in daily returns.",
            "Any open position at sample end is reported but excluded from completed trade returns.",
            "Funding is applied only when its settlement timestamp exactly matches an hourly candle timestamp.",
            "The historical funding file may not cover the full price-data interval.",
            "The strategy's original 2x equity notional fraction, 3x exchange leverage, stops, cooldown and re-entry state machine are preserved by the production runner."
        ]
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=Path("research-data"))
    parser.add_argument("--out", type=Path, default=Path("research-data/strategy-adapters"))
    args = parser.parse_args()
    result = replay(args.data, args.out)
    (args.out / "B_BALANCED_adapter_report.json").write_text(
        json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
