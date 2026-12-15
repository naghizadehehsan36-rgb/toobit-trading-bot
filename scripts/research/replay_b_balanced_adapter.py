#!/usr/bin/env python3
"""Replay B_BALANCED through the production state machine with daily MTM equity."""
from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import datetime, timedelta, timezone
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
        return {
            int(row["settle_time_ms"]): float(row["settle_rate"])
            for row in csv.DictReader(handle)
            if row.get("settle_time_ms") and row.get("settle_rate")
        }


def replay(data_dir: Path, output_dir: Path) -> dict:
    bars = read_bars(data_dir / "toobit_1h_BTC.csv")
    funding = read_funding(data_dir / "toobit_funding_BTC.csv")

    # The production runner samples rsi_buffer[::4]. Anchor warmup at a UTC
    # 4h boundary so every sampled close remains on the intended 4h phase.
    warmup_start = next(
        (i for i, bar in enumerate(bars)
         if bar.timestamp.minute == 0 and bar.timestamp.hour % 4 == 0),
        None,
    )
    if warmup_start is None:
        raise ValueError("no UTC 4h-aligned hourly candle exists in the source data")
    first_execution = warmup_start + 248
    if first_execution >= len(bars):
        raise ValueError("not enough hourly bars after UTC-aligned warmup")
    warmup_bars = bars[warmup_start:first_execution]
    if len(warmup_bars) != 248:
        raise AssertionError("unexpected warmup length")
    if any(b.timestamp.hour % 4 for b in warmup_bars[::4]):
        raise AssertionError("RSI warmup sample phase is not UTC 4h-aligned")

    runner = BBalancedRunner()
    runner.warmup(warmup_bars)

    # Equity is compounded only when a trade closes. While a trade is open,
    # daily equity is marked to market against the equity at that trade's entry.
    realized_equity = 1.0
    open_trade_equity = None
    seen_trade_count = 0
    daily_marks: dict[str, float] = {}
    daily_rows = []
    previous_day = None

    for bar in bars[first_execution:]:
        before_state = runner.state.position_state
        before_open = runner.state.open_position
        rate = funding.get(int(bar.timestamp.timestamp() * 1000), 0.0)
        runner.tick(bar, rate)

        if before_state != "open" and runner.state.position_state == "open":
            open_trade_equity = realized_equity

        if len(runner.trades) > seen_trade_count:
            if len(runner.trades) != seen_trade_count + 1:
                raise RuntimeError("unexpected multiple B_BALANCED trade closes in one hourly tick")
            trade = runner.trades[-1]
            base = open_trade_equity if open_trade_equity is not None else realized_equity
            realized_equity = base * (1.0 + float(trade.net_pnl))
            if realized_equity <= 0:
                raise ValueError("B_BALANCED equity became non-positive")
            seen_trade_count = len(runner.trades)
            open_trade_equity = None

        marked_equity = realized_equity
        pos = runner.state.open_position
        if pos is not None:
            if open_trade_equity is None:
                open_trade_equity = realized_equity
            price_return = (bar.close - pos.entry_price) / pos.entry_price
            # Entry-side fee + slippage is charged immediately; exit-side cost
            # is booked by the production TradeRecord when the position closes.
            entry_cost = 0.0006 * pos.actual_frac
            open_pnl = price_return * pos.actual_frac + runner.state.current_trade_funding - entry_cost
            marked_equity = open_trade_equity * (1.0 + open_pnl)
        if marked_equity <= 0:
            raise ValueError("B_BALANCED marked equity became non-positive")

        day = bar.timestamp.date().isoformat()
        daily_marks[day] = marked_equity
        if previous_day is not None and day != previous_day:
            prior_equity = daily_marks[previous_day]
            daily_rows.append({
                "date": previous_day,
                "strategy": "B_BALANCED",
                "net_return": prior_equity / (daily_rows[-1]["_equity"] if daily_rows else 1.0) - 1.0,
            })
        previous_day = day

    # Convert daily equity marks to daily close-to-close returns.
    daily_rows = []
    prior = 1.0
    for day in sorted(daily_marks):
        marked = daily_marks[day]
        daily_rows.append({
            "date": day,
            "strategy": "B_BALANCED",
            "net_return": marked / prior - 1.0,
            "_equity": marked,
        })
        prior = marked
    for row in daily_rows:
        row.pop("_equity", None)

    trades = []
    for trade in runner.trades:
        trades.append({
            "strategy": "B_BALANCED",
            "trade_id": trade.trade_id,
            "entry_time": trade.entry_fill_ts,
            "exit_time": trade.exit_fill_ts,
            "side": "LONG",
            "entry_type": trade.entry_type,
            "exit_reason": trade.exit_reason,
            "actual_frac": trade.actual_frac,
            "gross_return_on_entry_equity": trade.gross_pnl,
            "funding_return_on_entry_equity": trade.funding_pnl,
            "cost_return_on_entry_equity": trade.cost_pnl,
            "net_return_on_entry_equity": trade.net_pnl,
        })

    output_dir.mkdir(parents=True, exist_ok=True)
    with (output_dir / "B_BALANCED_strategy_trades.csv").open("w", newline="", encoding="utf-8") as f:
        fields = list(trades[0]) if trades else [
            "strategy", "trade_id", "entry_time", "exit_time", "side", "entry_type",
            "exit_reason", "actual_frac", "gross_return_on_entry_equity",
            "funding_return_on_entry_equity", "cost_return_on_entry_equity",
            "net_return_on_entry_equity",
        ]
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(trades)
    with (output_dir / "B_BALANCED_strategy_daily_returns.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["date", "strategy", "net_return"])
        writer.writeheader()
        writer.writerows(daily_rows)

    first_day = daily_rows[0]["date"] if daily_rows else None
    last_day = daily_rows[-1]["date"] if daily_rows else None
    return {
        "strategy": "B_BALANCED",
        "source_engine": "toobit.b_balanced_3x.BBalancedRunner",
        "symbol": "BTC-SWAP-USDT",
        "timeframe": "1h",
        "source_data_start_utc": bars[0].timestamp.isoformat(),
        "source_data_end_utc": bars[-1].timestamp.isoformat(),
        "warmup_start_utc": warmup_bars[0].timestamp.isoformat(),
        "first_processed_bar_utc": bars[first_execution].timestamp.isoformat(),
        "warmup_bars": len(warmup_bars),
        "processed_bars": len(bars) - first_execution,
        "daily_equity_marks": len(daily_rows),
        "daily_mark_method": "daily close mark-to-market; realized equity compounded on completed trades; open position marked using native actual_frac and accrued funding",
        "completed_trades": len(trades),
        "open_position_at_end": runner.state.position_state in {"open", "pending_exit"},
        "funding_records_available": len(funding),
        "funding_matches": sum(
            1 for b in bars[first_execution:]
            if int(b.timestamp.timestamp() * 1000) in funding
        ),
        "funding_coverage_warning": "funding is applied only when settlement timestamp exactly matches an hourly candle open; unmatched settlements are not interpolated",
        "daily_window": {"start": first_day, "end": last_day},
        "limitations": [
            "The production runner's original entry, regime, cooldown, stop, hold and sizing rules are preserved.",
            "Historical fills use the production paper state machine's next-hour open and stop-fill assumptions; no order-book replay is available.",
            "Funding coverage is incomplete if the historical funding file does not span the full price-data interval.",
            "An open position at sample end is marked to market in daily equity but is not included in completed-trade statistics.",
        ],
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
