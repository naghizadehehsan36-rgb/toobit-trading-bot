#!/usr/bin/env python3
"""Independent, read-only portfolio aggregation engine.

Input files are produced by strategy-specific replay adapters:
  strategy_daily_returns.csv: date,strategy,net_return
  strategy_trades.csv: strategy,net_return
Returns are decimal fractions (0.01 = +1%). Every strategy must provide every
date in the shared comparison window; flat days must be explicit zero rows.
No exchange/account API is imported or called.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
from collections import defaultdict
from datetime import date
from pathlib import Path
from statistics import mean, pstdev

STRATEGIES = ("ST_BB", "DONCHIAN", "B_BALANCED", "REG_DIVERGENCE")


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def load_inputs(data_dir: Path):
    daily_rows = read_csv(data_dir / "strategy_daily_returns.csv")
    trade_rows = read_csv(data_dir / "strategy_trades.csv")
    daily: dict[str, dict[date, float]] = defaultdict(dict)
    trades: dict[str, list[float]] = defaultdict(list)

    for row in daily_rows:
        strategy = row["strategy"].strip()
        if strategy not in STRATEGIES:
            raise ValueError(f"unknown strategy in daily returns: {strategy}")
        day = date.fromisoformat(row["date"][:10])
        value = float(row["net_return"])
        if not math.isfinite(value) or value <= -1:
            raise ValueError(f"invalid daily return for {strategy} on {day}")
        if day in daily[strategy]:
            raise ValueError(f"duplicate daily row for {strategy} on {day}")
        daily[strategy][day] = value

    for row in trade_rows:
        strategy = row["strategy"].strip()
        if strategy not in STRATEGIES:
            raise ValueError(f"unknown strategy in trade returns: {strategy}")
        value = float(row["net_return"])
        if not math.isfinite(value) or value <= -1:
            raise ValueError(f"invalid trade return for {strategy}")
        trades[strategy].append(value)

    missing = [s for s in STRATEGIES if not daily[s]]
    if missing:
        raise ValueError("missing daily return series for: " + ", ".join(missing))
    date_sets = {s: set(daily[s]) for s in STRATEGIES}
    common = set.intersection(*date_sets.values())
    if not common:
        raise ValueError("strategies have no common comparison dates")
    if any(date_sets[s] != common for s in STRATEGIES):
        details = {s: {"first": min(date_sets[s]).isoformat(),
                       "last": max(date_sets[s]).isoformat(),
                       "rows": len(date_sets[s])} for s in STRATEGIES}
        raise ValueError("daily series must use the exact same date index; " + json.dumps(details))
    return daily, trades, sorted(common)


def curve_metrics(returns: list[float], dates: list[date]) -> dict:
    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    gross_win = gross_loss = 0.0
    curve = []
    for value in returns:
        equity *= 1.0 + value
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak)
        if value > 0:
            gross_win += value
        elif value < 0:
            gross_loss += -value
        curve.append(equity)
    elapsed_days = max(1, (dates[-1] - dates[0]).days)
    cagr = equity ** (365.25 / elapsed_days) - 1 if equity > 0 else -1.0
    return {
        "start": dates[0].isoformat(), "end": dates[-1].isoformat(),
        "observations": len(returns), "cumulative_return": equity - 1,
        "cagr": cagr, "max_drawdown": max_dd,
        "daily_profit_factor": gross_win / gross_loss if gross_loss else None,
        "ending_equity_from_1": equity, "daily_returns": returns,
        "equity_curve": curve,
    }


def trade_profit_factor(values: list[float]) -> float | None:
    wins = sum(x for x in values if x > 0)
    losses = -sum(x for x in values if x < 0)
    return wins / losses if losses else (None if not wins else float("inf"))


def correlation(a: list[float], b: list[float]) -> float | None:
    if len(a) != len(b) or len(a) < 2:
        return None
    ma, mb = mean(a), mean(b)
    da, db = [x - ma for x in a], [x - mb for x in b]
    denom = math.sqrt(sum(x*x for x in da) * sum(x*x for x in db))
    return sum(x*y for x, y in zip(da, db)) / denom if denom else None


def run(data_dir: Path, output: Path, weights: dict[str, float] | None = None) -> dict:
    daily, trades, dates = load_inputs(data_dir)
    weights = weights or {s: 0.25 for s in STRATEGIES}
    if set(weights) != set(STRATEGIES) or any(v < 0 for v in weights.values()):
        raise ValueError("weights must specify all four strategies with non-negative values")
    total_weight = sum(weights.values())
    if not math.isclose(total_weight, 1.0, rel_tol=0, abs_tol=1e-9):
        raise ValueError(f"strategy weights must sum to 1.0, got {total_weight}")

    series = {s: [daily[s][d] for d in dates] for s in STRATEGIES}
    individual = {}
    for strategy in STRATEGIES:
        metric = curve_metrics(series[strategy], dates)
        metric["trade_count"] = len(trades[strategy])
        metric["trade_profit_factor"] = trade_profit_factor(trades[strategy])
        metric.pop("daily_returns")
        metric.pop("equity_curve")
        individual[strategy] = metric

    portfolio_returns = [
        sum(weights[s] * series[s][i] for s in STRATEGIES)
        for i in range(len(dates))
    ]
    portfolio = curve_metrics(portfolio_returns, dates)
    portfolio.pop("daily_returns")
    portfolio.pop("equity_curve")
    correlations = {
        a: {b: correlation(series[a], series[b]) for b in STRATEGIES}
        for a in STRATEGIES
    }
    result = {
        "engine": "independent_strategy_portfolio_aggregator_v1",
        "mode": "read_only_research",
        "capital_allocation": weights,
        "allocation_policy": "fixed weights; no daily rebalancing of capital between strategies; daily PnL is combined on initial portfolio capital",
        "comparison_window": {"start": dates[0].isoformat(), "end": dates[-1].isoformat(),
                              "days": (dates[-1] - dates[0]).days + 1,
                              "common_date_count": len(dates)},
        "strategies": individual,
        "portfolio": portfolio,
        "daily_return_correlation": correlations,
        "limitations": [
            "The engine aggregates strategy-level daily net returns; it does not generate signals or fills.",
            "Strategy adapters must preserve each strategy's native rules and include fees, slippage and funding where data exists.",
            "All four adapters must export the same daily date index; flat days must be explicit zero returns.",
            "Trade profit factor is calculated from supplied completed net trades; daily profit factor is a separate metric.",
            "A common-window result is not a substitute for separate all-available-history results."
        ]
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=Path("research-data/portfolio-input"))
    parser.add_argument("--out", type=Path, default=Path("research-data/portfolio-backtest.json"))
    args = parser.parse_args()
    result = run(args.data, args.out)
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
