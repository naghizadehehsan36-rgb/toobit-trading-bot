"""Independent Toobit executor for the source B_balanced_3x strategy.

Strategy rules are ported from upstream PaperRunnerV2 / LiveService:
BTC-SWAP-USDT, 1h bars, 4h RSI(20)>70 regime, hybrid 0.75% pullback /
0.25% breakout re-entry, six entries per zone, 2-bar cooldown, 24-bar hold,
2x available-equity notional, exchange leverage 3x, 1.25% close-based alpha
stop, and 2.5% intrabar CONTRACT_PRICE STOP_MARKET catastrophe stop.

This module does not import the Supertrend/Donchian portfolio controller,
global daily-risk gate, or global leverage selector.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from typing import Any

from .client import ToobitAPIError, ToobitFuturesClient
from .market_data import ToobitMarketData
from .sizing import contract_quantity_rules
from .strategies.registry import register_strategy

STRATEGY_ID = "b_balanced_3x"
SYMBOL = "BTC-SWAP-USDT"
INTERVAL_MS = 3_600_000
STATE_PATH_DEFAULT = ".state/b_balanced_3x/runner.json"
EXECUTION_STATE_PATH_DEFAULT = ".state/b_balanced_3x/execution.json"
SOURCE_CONFIG = {
    "regime_rsi_period": 20,
    "regime_threshold": 70.0,
    "entry_mode": "hybrid",
    "pullback_pct": 0.0075,
    "breakout_pct": 0.0025,
    "max_entries_per_zone": 6,
    "cooldown_bars": 2,
    "hold_bars": 24,
    "exchange_leverage": 3,
    "base_frac": 2.0,
    "max_frac": 3.0,
    "alpha_stop_pct": 0.0125,
    "catastrophe_stop_pct": 0.025,
    "fee_per_side": 0.0005,
    "slip_per_side": 0.0001,
    "allocation_pct": 1.0,
    "max_cap_usdt": None,
}
D = Decimal


@dataclass
class MarketBar:
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass
class RegimeZone:
    zone_id: int
    start_ts: datetime
    end_ts: datetime | None = None
    entry_count: int = 0
    zone_high: float = 0.0


@dataclass
class OpenPosition:
    entry_bar_ts: datetime
    entry_price: float
    actual_frac: float
    alpha_stop_level: float
    catastrophe_stop_level: float
    hold_target: int
    bars_held: int = 0
    zone_id: int = 0
    zone_entry_number: int = 0
    entry_type: str = "base"
    max_adverse: float = 0.0
    quantity_contracts: str = "0"
    funding_pnl_usdt: float = 0.0
    intended_entry_price: float | None = None


@dataclass
class PendingOrder:
    order_type: str
    intended_price: float
    reason: str = ""
    actual_frac: float = 0.0
    entry_type: str = ""
    zone_id: int = 0
    zone_entry_number: int = 0


@dataclass
class TradeRecord:
    candidate_id: str
    trade_id: int
    zone_id: int
    zone_entry_number: int
    regime_signal_ts: str
    exec_signal_ts: str
    entry_fill_ts: str
    exit_fill_ts: str
    entry_type: str
    intended_entry_price: float
    realized_fill_price: float
    entry_slippage: float
    actual_frac: float
    alpha_stop_level: float
    catastrophe_stop_level: float
    hold_bars_target: int
    hold_bars_actual: int
    exit_reason: str
    exit_price: float
    exit_slippage: float
    gross_pnl: float
    funding_pnl: float
    cost_pnl: float
    net_pnl: float
    monitor_flags: list[str]
    max_adverse_during_trade: float


@dataclass
class RunnerState:
    position_state: str = "flat"
    current_zone: RegimeZone | None = None
    open_position: OpenPosition | None = None
    pending_order: PendingOrder | None = None
    next_trade_id: int = 1
    next_zone_id: int = 1
    regime_active: bool = False
    last_4h_bar_ts: datetime | None = None
    last_rsi_value: float | None = None
    total_funding_accrued: float = 0.0
    current_trade_funding: float = 0.0
    bars_since_last_exit: int = 999


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _rsi(closes: list[float], period: int) -> float | None:
    if len(closes) < period + 1:
        return None
    changes = [closes[i] - closes[i - 1] for i in range(len(closes) - period, len(closes))]
    gains = sum(max(x, 0.0) for x in changes) / period
    losses = sum(max(-x, 0.0) for x in changes) / period
    if losses == 0:
        return 100.0
    rs = gains / losses
    return 100.0 - (100.0 / (1.0 + rs))


class BBalancedRunner:
    """Pure source-rule state machine with complete durable state."""

    def __init__(self) -> None:
        self.state = RunnerState()
        self.trades: list[TradeRecord] = []
        self.rsi_buffer: list[float] = []
        self.last_bar_ts: datetime | None = None

    def warmup(self, bars: list[MarketBar]) -> None:
        if len(bars) < 84:
            raise RuntimeError("B_balanced_3x needs at least 84 completed 1h bars for RSI(20) 4h warmup")
        aligned = [bar for bar in bars if bar.timestamp.hour % 4 == 0 and bar.timestamp.minute == 0]
        if len(aligned) < 21:
            raise RuntimeError("B_balanced_3x has insufficient 4h-aligned RSI history")
        # Match upstream warmup: keep the complete hourly close buffer; the
        # strategy samples closes[::4] on UTC 4h boundaries.
        self.rsi_buffer = [bar.close for bar in bars][-2000:]
        self.last_bar_ts = bars[-1].timestamp

    def tick(self, bar: MarketBar, funding_rate: float = 0.0, *, allow_entries: bool = True) -> list[str]:
        events: list[str] = []
        # 1. Execute prior pending orders at this bar's open (paper-state fill).
        if self.state.pending_order:
            self._execute_pending(bar, events)
        # 2. Update hourly close buffer.
        self.rsi_buffer.append(bar.close)
        if len(self.rsi_buffer) > 2000:
            # Keep the slice length divisible by four to preserve the original
            # closes[::4] sampling phase.
            self.rsi_buffer = self.rsi_buffer[-2000:]
        # 3. Regime update on UTC 4h boundaries.
        if bar.timestamp.hour % 4 == 0 and bar.timestamp.minute == 0:
            self._update_regime(bar, events)
        # 4. Position management.
        if self.state.position_state == "open" and self.state.open_position:
            self._check_open_position(bar, funding_rate, events)
        # 5. Entry checks.
        if self.state.position_state == "flat" and self.state.regime_active and self.state.current_zone:
            self.state.bars_since_last_exit += 1
            if allow_entries:
                self._check_entry_signal(bar, events)
        self.last_bar_ts = bar.timestamp
        return events

    def _update_regime(self, bar: MarketBar, events: list[str]) -> None:
        self.state.last_4h_bar_ts = bar.timestamp
        sampled = self.rsi_buffer[::4] if len(self.rsi_buffer) >= 4 else self.rsi_buffer
        if len(sampled) < SOURCE_CONFIG["regime_rsi_period"] + 1:
            return
        value = _rsi(sampled, SOURCE_CONFIG["regime_rsi_period"])
        self.state.last_rsi_value = value
        was_active = self.state.regime_active
        now_active = value is not None and value > SOURCE_CONFIG["regime_threshold"]
        if now_active and not was_active:
            zone = RegimeZone(
                zone_id=self.state.next_zone_id,
                start_ts=bar.timestamp,
                zone_high=bar.close,
            )
            self.state.current_zone = zone
            self.state.next_zone_id += 1
            self.state.regime_active = True
            events.append(f"REGIME_OPEN zone={zone.zone_id} rsi={value:.1f}")
        elif not now_active and was_active:
            if self.state.current_zone:
                self.state.current_zone.end_ts = bar.timestamp
            self.state.regime_active = False
            events.append(f"REGIME_CLOSE rsi={value:.1f}")
        elif now_active and self.state.current_zone and bar.close > self.state.current_zone.zone_high:
            self.state.current_zone.zone_high = bar.close

    def _check_open_position(self, bar: MarketBar, funding_rate: float, events: list[str]) -> None:
        pos = self.state.open_position
        assert pos is not None
        if funding_rate:
            funding_pnl = -funding_rate * pos.actual_frac
            self.state.current_trade_funding += funding_pnl
            self.state.total_funding_accrued += funding_pnl
        adverse = (pos.entry_price - bar.low) / pos.entry_price
        pos.max_adverse = max(pos.max_adverse, adverse)
        if bar.low <= pos.catastrophe_stop_level:
            self._close_position(bar, pos.catastrophe_stop_level, "catastrophe_stop", events)
            return
        if bar.close <= pos.alpha_stop_level:
            self.state.pending_order = PendingOrder(
                order_type="exit", intended_price=bar.close, reason="alpha_stop"
            )
            self.state.position_state = "pending_exit"
            events.append(f"ALPHA_STOP_TRIGGERED close={bar.close:.8f}")
            return
        pos.bars_held += 1
        if pos.bars_held >= pos.hold_target:
            self.state.pending_order = PendingOrder(
                order_type="exit", intended_price=bar.close, reason="time_stop"
            )
            self.state.position_state = "pending_exit"
            events.append(f"TIME_STOP bars_held={pos.bars_held}")

    def _close_position(self, bar: MarketBar, fill_price: float, reason: str, events: list[str]) -> None:
        pos = self.state.open_position
        assert pos is not None
        raw = (fill_price - pos.entry_price) / pos.entry_price
        gross = raw * pos.actual_frac
        funding = self.state.current_trade_funding
        costs = 2 * (SOURCE_CONFIG["fee_per_side"] + SOURCE_CONFIG["slip_per_side"]) * pos.actual_frac
        net = gross + funding - costs
        zone = self.state.current_zone
        self.trades.append(TradeRecord(
            candidate_id=STRATEGY_ID, trade_id=self.state.next_trade_id,
            zone_id=pos.zone_id, zone_entry_number=pos.zone_entry_number,
            regime_signal_ts=zone.start_ts.isoformat() if zone else "",
            exec_signal_ts=pos.entry_bar_ts.isoformat(),
            entry_fill_ts=pos.entry_bar_ts.isoformat(), exit_fill_ts=bar.timestamp.isoformat(),
            entry_type=pos.entry_type, intended_entry_price=pos.entry_price,
            realized_fill_price=pos.entry_price, entry_slippage=0.0,
            actual_frac=pos.actual_frac, alpha_stop_level=pos.alpha_stop_level,
            catastrophe_stop_level=pos.catastrophe_stop_level,
            hold_bars_target=pos.hold_target, hold_bars_actual=pos.bars_held,
            exit_reason=reason, exit_price=fill_price, exit_slippage=0.0,
            gross_pnl=gross, funding_pnl=funding, cost_pnl=-costs, net_pnl=net,
            monitor_flags=[], max_adverse_during_trade=pos.max_adverse,
        ))
        self.state.next_trade_id += 1
        events.append(f"TRADE_CLOSE #{self.trades[-1].trade_id} reason={reason} pnl={net*100:+.2f}%")
        self.state.open_position = None
        self.state.position_state = "flat"
        self.state.bars_since_last_exit = 0
        self.state.current_trade_funding = 0.0

    def _check_entry_signal(self, bar: MarketBar, events: list[str]) -> None:
        zone = self.state.current_zone
        if zone is None or zone.entry_count >= SOURCE_CONFIG["max_entries_per_zone"]:
            return
        min_bars = SOURCE_CONFIG["hold_bars"] + SOURCE_CONFIG["cooldown_bars"]
        if zone.entry_count > 0 and self.state.bars_since_last_exit < min_bars:
            return
        if zone.entry_count == 0:
            self._queue_entry(bar, "base", events)
            return
        pullback = (
            SOURCE_CONFIG["entry_mode"] in {"pullback", "hybrid"}
            and zone.zone_high > 0
            and (zone.zone_high - bar.close) / zone.zone_high >= SOURCE_CONFIG["pullback_pct"]
        )
        breakout = (
            SOURCE_CONFIG["entry_mode"] in {"breakout", "hybrid"}
            and zone.zone_high > 0
            and (bar.close - zone.zone_high) / zone.zone_high >= SOURCE_CONFIG["breakout_pct"]
        )
        if pullback:
            self._queue_entry(bar, "reentry_pullback", events)
        elif breakout:
            self._queue_entry(bar, "reentry_breakout", events)
        if bar.close > zone.zone_high:
            zone.zone_high = bar.close

    def _queue_entry(self, bar: MarketBar, kind: str, events: list[str]) -> None:
        zone = self.state.current_zone
        assert zone is not None
        zone.entry_count += 1
        frac = min(SOURCE_CONFIG["base_frac"], SOURCE_CONFIG["max_frac"])
        self.state.pending_order = PendingOrder(
            order_type="entry", intended_price=bar.close, actual_frac=frac,
            entry_type=kind, zone_id=zone.zone_id,
            zone_entry_number=zone.entry_count,
        )
        self.state.position_state = "pending_entry"
        events.append(f"ENTRY_SIGNAL type={kind} zone={zone.zone_id} entry#{zone.entry_count}")

    def _execute_pending(self, bar: MarketBar, events: list[str]) -> None:
        order = self.state.pending_order
        assert order is not None
        if order.order_type == "entry":
            price = bar.open
            self.state.open_position = OpenPosition(
                entry_bar_ts=bar.timestamp, entry_price=price,
                actual_frac=order.actual_frac,
                alpha_stop_level=price * (1 - SOURCE_CONFIG["alpha_stop_pct"]),
                catastrophe_stop_level=price * (1 - SOURCE_CONFIG["catastrophe_stop_pct"]),
                hold_target=SOURCE_CONFIG["hold_bars"],
                zone_id=order.zone_id, zone_entry_number=order.zone_entry_number,
                entry_type=order.entry_type, intended_entry_price=price,
            )
            self.state.position_state = "open"
            self.state.current_trade_funding = 0.0
            events.append(f"ENTRY_FILL price={price:.8f} frac={order.actual_frac:.2f}")
        elif order.order_type == "exit" and self.state.open_position:
            self._close_position(bar, bar.open, order.reason, events)
        self.state.pending_order = None

    def save(self, path: str | os.PathLike[str]) -> None:
        zone = asdict(self.state.current_zone) if self.state.current_zone else None
        if zone:
            zone["start_ts"] = _iso(self.state.current_zone.start_ts)
            zone["end_ts"] = _iso(self.state.current_zone.end_ts)
        pos = asdict(self.state.open_position) if self.state.open_position else None
        if pos:
            pos["entry_bar_ts"] = _iso(self.state.open_position.entry_bar_ts)
        pending = asdict(self.state.pending_order) if self.state.pending_order else None
        payload = {
            "version": 1,
            "state": {
                **{k: v for k, v in asdict(self.state).items()
                   if k not in {"current_zone", "open_position", "pending_order", "last_4h_bar_ts"}},
                "current_zone": zone, "open_position": pos, "pending_order": pending,
                "last_4h_bar_ts": _iso(self.state.last_4h_bar_ts),
            },
            "rsi_buffer": self.rsi_buffer,
            "last_bar_ts": _iso(self.last_bar_ts),
            "trades": [asdict(x) for x in self.trades[-500:]],
        }
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, sort_keys=True, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, dest)

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> "BBalancedRunner":
        runner = cls()
        src = Path(path)
        if not src.exists():
            return runner
        try:
            payload = json.loads(src.read_text(encoding="utf-8"))
            if payload.get("version") != 1 or not isinstance(payload.get("state"), dict):
                raise ValueError("unsupported B_balanced_3x state version")
            raw = payload["state"]
            zone = raw.get("current_zone")
            pos = raw.get("open_position")
            pending = raw.get("pending_order")
            runner.state = RunnerState(
                position_state=raw["position_state"],
                current_zone=RegimeZone(
                    **{**zone, "start_ts": _dt(zone["start_ts"]), "end_ts": _dt(zone.get("end_ts"))}
                ) if zone else None,
                open_position=OpenPosition(
                    **{**pos, "entry_bar_ts": _dt(pos["entry_bar_ts"])}
                ) if pos else None,
                pending_order=PendingOrder(**pending) if pending else None,
                next_trade_id=int(raw["next_trade_id"]),
                next_zone_id=int(raw["next_zone_id"]),
                regime_active=bool(raw["regime_active"]),
                last_4h_bar_ts=_dt(raw.get("last_4h_bar_ts")),
                last_rsi_value=raw.get("last_rsi_value"),
                total_funding_accrued=float(raw.get("total_funding_accrued", 0)),
                current_trade_funding=float(raw.get("current_trade_funding", 0)),
                bars_since_last_exit=int(raw.get("bars_since_last_exit", 999)),
            )
            runner.rsi_buffer = [float(x) for x in payload.get("rsi_buffer", [])]
            runner.last_bar_ts = _dt(payload.get("last_bar_ts"))
            runner.trades = [TradeRecord(**row) for row in payload.get("trades", [])]
            if runner.state.position_state not in {"flat", "pending_entry", "open", "pending_exit"}:
                raise ValueError("invalid B_balanced_3x position state")
            if runner.last_bar_ts is None or len(runner.rsi_buffer) < 84:
                raise ValueError("incomplete B_balanced_3x runner state")
            if runner.state.position_state == "open" and runner.state.open_position is None:
                raise ValueError("open state lacks a durable position")
            if runner.state.position_state == "pending_entry" and runner.state.pending_order is None:
                raise ValueError("pending-entry state lacks a durable order")
            return runner
        except Exception as exc:
            raise ValueError(f"cannot safely restore B_balanced_3x state: {exc}") from exc


def _parse_bar(row: list[Any]) -> MarketBar:
    if not isinstance(row, (list, tuple)) or len(row) < 6:
        raise ValueError("malformed Toobit 1h kline")
    ts = datetime.fromtimestamp(int(row[0]) / 1000, tz=timezone.utc)
    values = [float(row[i]) for i in (1, 2, 3, 4, 5)]
    if any(not (value > 0) for value in values[:4]):
        raise ValueError("invalid Toobit 1h OHLC")
    return MarketBar(ts, *values)


def _closed_bars(client: ToobitFuturesClient) -> tuple[int, list[MarketBar]]:
    market = ToobitMarketData(client)
    server = market.server_time()
    start = max(0, server - 250 * INTERVAL_MS)
    rows = market.klines(
        SYMBOL, interval="1h", limit=250,
        start_time_ms=start, end_time_ms=server,
    )
    bars = [_parse_bar(row) for row in rows]
    bars = sorted((bar for bar in bars if int(bar.timestamp.timestamp() * 1000) + INTERVAL_MS <= server), key=lambda x: x.timestamp)
    if len(bars) < 84:
        raise RuntimeError("Toobit returned fewer than 84 completed BTC 1h bars")
    for left, right in zip(bars, bars[1:]):
        if int((right.timestamp - left.timestamp).total_seconds() * 1000) != INTERVAL_MS:
            raise RuntimeError("Gap detected in Toobit BTC 1h candles; B_balanced_3x cycle halted")
    return server, bars


def _catch_up_bars(
    client: ToobitFuturesClient, last_bar_ts: datetime, server_time_ms: int,
    recent_bars: list[MarketBar],
) -> list[MarketBar]:
    """Return all completed hourly bars after persisted state in strict order."""
    expected_first = int(last_bar_ts.timestamp() * 1000) + INTERVAL_MS
    latest_ts = recent_bars[-1].timestamp
    if latest_ts <= last_bar_ts:
        return []
    by_ts = {int(bar.timestamp.timestamp() * 1000): bar for bar in recent_bars}
    if len(by_ts) == len(recent_bars) and int(last_bar_ts.timestamp() * 1000) in by_ts:
        candidates = [bar for bar in recent_bars if bar.timestamp > last_bar_ts]
    else:
        market = ToobitMarketData(client)
        rows = market.klines(
            SYMBOL, interval="1h", limit=1000,
            start_time_ms=expected_first, end_time_ms=server_time_ms,
        )
        parsed = [_parse_bar(row) for row in rows]
        candidates = sorted(
            (bar for bar in parsed
             if int(bar.timestamp.timestamp() * 1000) >= expected_first
             and int(bar.timestamp.timestamp() * 1000) + INTERVAL_MS <= server_time_ms),
            key=lambda bar: bar.timestamp,
        )
        if not candidates or candidates[-1].timestamp < latest_ts:
            raise RuntimeError("B_balanced_3x catch-up window is incomplete; fail-closed recovery required")
    previous = last_bar_ts
    for bar in candidates:
        if int((bar.timestamp - previous).total_seconds() * 1000) != INTERVAL_MS:
            raise RuntimeError("B_balanced_3x catch-up contains a missing, duplicate, or out-of-order hourly bar")
        previous = bar.timestamp
    if previous != latest_ts:
        raise RuntimeError("B_balanced_3x catch-up does not reach the latest completed hourly bar")
    return candidates


def _account_available(client: ToobitFuturesClient) -> Decimal:
    rows = [x for x in client.get_futures_balance() if x.get("coin") == "USDT"]
    if len(rows) != 1:
        raise ToobitAPIError("B_balanced_3x requires exactly one USDT futures balance row")
    available = D(str(rows[0]["availableBalance"]))
    if not available.is_finite() or available < 0:
        raise ToobitAPIError("Invalid B_balanced_3x available balance")
    return available


def _quantity_for_notional(
    client: ToobitFuturesClient, notional: Decimal, price: Decimal,
    *, available_balance: Decimal | None = None,
) -> Decimal:
    contract = client.get_contract(SYMBOL)
    minimum, step = contract_quantity_rules(contract)
    multiplier = D(str(contract["contractMultiplier"]))
    minimum_valid = (minimum / step).to_integral_value(rounding="ROUND_CEILING") * step
    minimum_notional = minimum_valid * price * multiplier
    raw = notional / (price * multiplier)
    quantity = (raw / step).to_integral_value(rounding=ROUND_DOWN) * step
    if quantity < minimum_valid:
        # B_BALANCED uses 3x exchange leverage; include entry fee/slippage reserve.
        available = available_balance if available_balance is not None else D("0")
        required_margin_and_costs = minimum_notional / D(str(SOURCE_CONFIG["exchange_leverage"])) + minimum_notional * D("0.0006")
        if required_margin_and_costs > available:
            raise ValueError(
                f"B_balanced_3x minimum order needs {required_margin_and_costs} USDT "
                f"margin plus entry cost reserve; only {available} USDT is available"
            )
        quantity = minimum_valid
    return quantity


def _funding_rate_for_bar(client: ToobitFuturesClient, bar: MarketBar, available: Decimal) -> float:
    # Use the actual signed account funding settlement, not another strategy's
    # risk/funding proxy. Dedicated B_BALANCED account trades BTC only.
    start = int(bar.timestamp.timestamp() * 1000)
    flows = client.get_balance_flows(
        start_time_ms=max(0, start - 60_000),
        end_time_ms=start + 60_000,
        limit=100,
    )
    funding = D("0")
    for row in flows:
        if str(row.get("flowType")) == "FUNDING_SETTLEMENT" and row.get("coinId", row.get("coin")) == "USDT":
            funding += D(str(row["change"]))
    notional = available * D(str(SOURCE_CONFIG["base_frac"]))
    if notional <= 0 or funding == 0:
        return 0.0
    # PaperRunner convention: long funding PnL fraction = -rate * notional/equity.
    return float(-funding / notional)


def _load_execution_state(path: str) -> dict[str, Any]:
    src = Path(path)
    if not src.exists():
        return {"version": 1, "halted": False, "halt_reason": "", "stop_order_id": None, "entry_in_flight": False, "entry_attempted": False}
    payload = json.loads(src.read_text(encoding="utf-8"))
    if payload.get("version") != 1:
        raise ValueError("unsupported B_balanced_3x execution state")
    return payload


def _save_execution_state(path: str, state: dict[str, Any]) -> None:
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_text(json.dumps(state, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, dest)


def _live_reconcile(client: ToobitFuturesClient, runner: BBalancedRunner, execution: dict[str, Any]) -> dict[str, Any]:
    all_positions = [
        row for row in client.get_futures_positions(symbol=SYMBOL)
        if row.get("symbol") == SYMBOL and abs(D(str(row.get("position", "0")))) > 0
    ]
    if any(str(row.get("side", "")).upper() != "LONG" for row in all_positions):
        raise ToobitAPIError("A non-LONG/manual BTC position exists; B_balanced_3x will not manage it")
    rows = all_positions
    if len(rows) > 1:
        raise ToobitAPIError("Multiple BTC position rows; B_balanced_3x halted")
    stops = [
        row for row in client.get_open_algo_orders(SYMBOL, stop_category="STOP")
        if row.get("symbol") == SYMBOL and row.get("positionSide") == "LONG"
        and row.get("type") == "STOP_MARKET" and row.get("status") == "ORDER_NEW"
    ]
    if not rows:
        if runner.state.position_state in {"open", "pending_exit"} and runner.state.open_position:
            # The exchange-side catastrophe order or a manual action closed it
            # while the runner was offline. Reconcile flat before new risk.
            pos = runner.state.open_position
            bar = MarketBar(
                runner.last_bar_ts or datetime.now(timezone.utc),
                pos.entry_price, pos.entry_price, pos.catastrophe_stop_level,
                pos.entry_price, 0.0,
            )
            events: list[str] = []
            runner._close_position(bar, pos.catastrophe_stop_level, "exchange_flat_reconciled", events)
        if stops:
            for stop in stops:
                if not stop.get("orderId"):
                    raise ToobitAPIError("Orphan B_balanced_3x STOP_MARKET lacks orderId")
                result = client._request(
                    "DELETE", "/api/v2/futures/algo-order",
                    {"orderId": stop["orderId"], "category": "USDT"}, signed=True,
                )
                if not isinstance(result, dict) or result.get("data", {}).get("status") != "ORDER_CANCELED":
                    raise ToobitAPIError("Could not cancel orphan B_balanced_3x catastrophe stop")
        if runner.state.position_state in {"open", "pending_exit"}:
            raise ToobitAPIError("B_balanced_3x runner/exchange position reconciliation failed")
        if execution.get("entry_in_flight"):
            execution["halted"] = True
            execution["halt_reason"] = "entry submission outcome is ambiguous and no BTC position is visible; manual order reconciliation required"
            _save_execution_state(
                os.getenv("TOOBIT_B_BALANCED_EXECUTION_STATE_PATH", EXECUTION_STATE_PATH_DEFAULT),
                execution,
            )
            raise ToobitAPIError(execution["halt_reason"])
        if runner.state.position_state == "pending_entry" and execution.get("entry_attempted"):
            # A confirmed zero-fill entry may have been interrupted before the
            # reset was persisted. Do not replay that stale pending order.
            runner.state.pending_order = None
            runner.state.position_state = "flat"
            runner.state.open_position = None
            if runner.state.current_zone:
                runner.state.current_zone.entry_count = max(0, runner.state.current_zone.entry_count - 1)
            execution["entry_attempted"] = False
        if execution.get("halted"):
            execution["halted"] = False
            execution["halt_reason"] = ""
        return {"exchange_position": "FLAT", "stop_count": 0}
    if execution.get("halted"):
        raise ToobitAPIError(f"B_balanced_3x is halted with BTC exposure: {execution.get('halt_reason')}")
    row = rows[0]
    if runner.state.position_state == "pending_entry" and runner.state.pending_order and execution.get("entry_in_flight"):
        # A process may have stopped after Toobit filled the MARKET entry but
        # before the local state was advanced. Recover only this known pending
        # B strategy entry, on its dedicated BTC-only account.
        pending = runner.state.pending_order
        actual_qty = D(str(row["position"]))
        actual_entry = D(str(row["avgPrice"]))
        runner.state.open_position = OpenPosition(
            entry_bar_ts=runner.last_bar_ts or datetime.now(timezone.utc),
            entry_price=float(actual_entry), actual_frac=float(pending.actual_frac),
            alpha_stop_level=float(actual_entry * D("0.9875")),
            catastrophe_stop_level=float(actual_entry * D("0.975")),
            hold_target=SOURCE_CONFIG["hold_bars"],
            zone_id=pending.zone_id, zone_entry_number=pending.zone_entry_number,
            entry_type=pending.entry_type, quantity_contracts=str(actual_qty),
            intended_entry_price=pending.intended_price,
        )
        runner.state.position_state = "open"
        runner.state.pending_order = None
        runner.state.current_trade_funding = 0.0
    if runner.state.position_state not in {"open", "pending_exit"} or runner.state.open_position is None:
        raise ToobitAPIError("BTC position exists without an in-flight B_balanced_3x entry; left untouched")
    qty = D(str(row["position"]))
    expected = D(str(runner.state.open_position.quantity_contracts))
    if expected > 0 and qty != expected:
        raise ToobitAPIError("B_balanced_3x exchange quantity differs from persisted strategy state")
    if int(row.get("leverage", 0)) != SOURCE_CONFIG["exchange_leverage"]:
        raise ToobitAPIError("B_balanced_3x live position is not configured at source 3x leverage")
    pos = runner.state.open_position
    correct = [
        stop for stop in stops
        if stop.get("triggerBy") == "CONTRACT_PRICE"
        and D(str(stop.get("stopPrice", "0"))) == D(str(pos.catastrophe_stop_level))
        and D(str(stop.get("origQty", "0"))) >= qty
    ]
    if len(stops) > 1 or len(correct) > 1:
        raise ToobitAPIError("Duplicate B_balanced_3x catastrophe orders; manual reconciliation required")
    if correct:
        execution["stop_order_id"] = correct[0].get("orderId")
    if execution.get("entry_in_flight"):
        execution["entry_in_flight"] = False
        execution["entry_attempted"] = False
        execution["halted"] = False
        execution["halt_reason"] = ""
    if not correct:
        if stops:
            raise ToobitAPIError("Unexpected B_balanced_3x stop parameters; manual reconciliation required")
        try:
            placed = client.place_b_balanced_catastrophe_stop(
                SYMBOL, "LONG", qty, D(str(pos.catastrophe_stop_level))
            )
            pos.catastrophe_stop_level = float(placed["effectiveStopPrice"])
            execution["stop_order_id"] = placed["order"].get("orderId")
        except Exception as stop_error:
            try:
                close = client.close_b_balanced_market_position(
                    SYMBOL, require_catastrophe_stop=False
                )
                actual_exit = D(str(close.get("averageFillPrice", "0")))
                fill = float(actual_exit) if actual_exit.is_finite() and actual_exit > 0 else pos.catastrophe_stop_level
                synthetic = MarketBar(
                    runner.last_bar_ts or datetime.now(timezone.utc),
                    pos.entry_price, pos.entry_price, pos.catastrophe_stop_level,
                    fill, 0.0,
                )
                runner._close_position(synthetic, fill, "emergency_close_missing_catastrophe_stop", [])
                execution["stop_order_id"] = None
                return {"exchange_position": "FLAT", "stop_count": 0,
                        "emergency_close": close, "stop_error": str(stop_error)}
            except Exception as close_error:
                execution["halted"] = True
                execution["halt_reason"] = (
                    f"catastrophe stop missing and emergency close failed: {close_error}; "
                    f"stop_error={stop_error}"
                )
                _save_execution_state(
                    os.getenv("TOOBIT_B_BALANCED_EXECUTION_STATE_PATH", EXECUTION_STATE_PATH_DEFAULT),
                    execution,
                )
                raise ToobitAPIError(
                    "CRITICAL: B_balanced_3x has unprotected BTC exposure and emergency close failed"
                ) from close_error
    return {"exchange_position": "OPEN", "quantity": str(qty), "stop_count": 1}


def execute(
    client: ToobitFuturesClient | None = None, *,
    allow_entries: bool = True, allow_exits: bool = True,
) -> dict[str, Any]:
    """Run only B_balanced_3x. Live mode is additionally gated by environment."""
    api = client or ToobitFuturesClient()
    server, bars = _closed_bars(api)
    state_path = os.getenv("TOOBIT_STRATEGY_STATE_PATH", STATE_PATH_DEFAULT)
    exec_path = os.getenv("TOOBIT_B_BALANCED_EXECUTION_STATE_PATH", EXECUTION_STATE_PATH_DEFAULT)
    live_enabled = os.getenv("TOOBIT_LIVE_TRADING_ENABLED", "").lower() == "true"
    runner_path = Path(state_path)
    if not runner_path.exists():
        runner = BBalancedRunner()
        runner.warmup(bars[:-1])
        runner.save(state_path)
        return {
            "strategy_id": STRATEGY_ID, "mode": "WARMUP_ONLY",
            "symbol": SYMBOL, "interval": "1h",
            "warmup_bars": len(bars) - 1,
            "last_processed_bar": _iso(runner.last_bar_ts),
            "live_orders_allowed": False,
        }
    runner = BBalancedRunner.load(state_path)
    latest = bars[-1]
    no_new_bar = bool(runner.last_bar_ts and latest.timestamp <= runner.last_bar_ts)

    # Reconcile the live exchange before deciding whether a multi-bar catch-up
    # is unsafe. A position may already have been closed by its exchange-side
    # catastrophe stop (or by the account owner) while Actions was delayed.
    # In that case _live_reconcile safely records the exchange-flat state and
    # historical bars can be replayed without touching live orders. If exposure
    # remains open, the existing fail-closed multi-bar guard still applies.
    execution: dict[str, Any] | None = None
    reconciliation: dict[str, Any] = {"exchange_position": "NOT_CHECKED"}
    if live_enabled and (allow_entries or allow_exits):
        execution = _load_execution_state(exec_path)
        if execution.get("halted"):
            raise RuntimeError(f"B_balanced_3x execution halted: {execution.get('halt_reason')}")
        reconciliation = _live_reconcile(api, runner, execution)
        if reconciliation.get("emergency_close"):
            runner.save(state_path)
            _save_execution_state(exec_path, execution)
            return {
                "strategy_id": STRATEGY_ID, "mode": "EMERGENCY_FLAT",
                "symbol": SYMBOL, "reconciliation": reconciliation,
                "position_state": runner.state.position_state,
                "live_orders_allowed": False,
                "reason": "Catastrophe protection could not be restored; position was flattened and no new entry will be attempted this cycle",
            }

    catch_up: list[MarketBar] = []
    if not no_new_bar and runner.last_bar_ts:
        catch_up = _catch_up_bars(api, runner.last_bar_ts, server, bars)
        if len(catch_up) > 1 and runner.state.position_state != "flat":
            raise RuntimeError(
                "B_balanced_3x missed hourly bars while a position/order is active; "
                f"missed_bars={len(catch_up)}, last_processed={_iso(runner.last_bar_ts)}, "
                f"latest_closed={_iso(latest.timestamp)}; exchange reconciliation completed, "
                "but replay remains unsafe while BTC exposure or an order is active"
            )
        for missed_bar in catch_up[:-1]:
            runner.tick(missed_bar, allow_entries=False)

    if no_new_bar and (not live_enabled or (not allow_entries and not allow_exits)):
        return {
            "strategy_id": STRATEGY_ID, "mode": "NO_NEW_CLOSED_BAR",
            "symbol": SYMBOL, "last_processed_bar": _iso(runner.last_bar_ts),
            "position_state": runner.state.position_state,
            "last_rsi": runner.state.last_rsi_value,
            "live_orders_allowed": False, "simulated_state_only": True,
        }

    if not live_enabled or not allow_entries and not allow_exits:
        preview = BBalancedRunner.load(state_path)
        if catch_up:
            for missed_bar in catch_up[:-1]:
                preview.tick(missed_bar, allow_entries=False)
        events = preview.tick(latest)
        preview.save(state_path)
        return {
            "strategy_id": STRATEGY_ID, "mode": "PREVIEW_ONLY",
            "symbol": SYMBOL, "interval": "1h",
            "latest_closed_bar": _iso(latest.timestamp),
            "catch_up_bars_replayed": max(0, len(catch_up) - 1),
            "close": latest.close, "last_rsi": preview.state.last_rsi_value,
            "position_state": preview.state.position_state,
            "events": events, "live_orders_allowed": False,
            "simulated_state_only": True, "source_rules": SOURCE_CONFIG,
        }

    if not allow_entries and runner.state.position_state == "pending_entry":
        return {
            "strategy_id": STRATEGY_ID, "mode": "ENTRIES_DISABLED",
            "reason": "B_balanced_3x entry signal is pending but entry permission is disabled",
            "live_orders_allowed": False,
        }
    if not allow_exits and runner.state.position_state == "pending_exit":
        return {
            "strategy_id": STRATEGY_ID, "mode": "EXITS_DISABLED",
            "reason": "B_balanced_3x exit signal is pending but exit permission is disabled",
            "live_orders_allowed": False,
        }

    if execution is None:
        execution = _load_execution_state(exec_path)
    if no_new_bar:
        runner.save(state_path)
        _save_execution_state(exec_path, execution)
        return {
            "strategy_id": STRATEGY_ID, "mode": "NO_NEW_CLOSED_BAR",
            "symbol": SYMBOL, "last_processed_bar": _iso(runner.last_bar_ts),
            "position_state": runner.state.position_state,
            "last_rsi": runner.state.last_rsi_value,
            "reconciliation": reconciliation, "live_orders_allowed": live_enabled,
        }
    available = _account_available(api)
    funding_rate = _funding_rate_for_bar(api, latest, available) if runner.state.position_state in {"open", "pending_entry"} else 0.0
    events = runner.tick(latest, funding_rate)
    report: dict[str, Any] = {
        "strategy_id": STRATEGY_ID, "mode": "B_BALANCED_CYCLE",
        "symbol": SYMBOL, "interval": "1h",
        "latest_closed_bar": _iso(latest.timestamp),
        "catch_up_bars_replayed": max(0, len(catch_up) - 1),
        "events": events, "last_rsi": runner.state.last_rsi_value,
        "position_state": runner.state.position_state,
        "reconciliation": reconciliation, "available_balance_usdt": available,
        "opened_positions": [], "closed_positions": [],
        "not_traded_opportunities": [],
    }

    # A source entry signal is queued at the just-closed candle. The next
    # candle has now begun; submit the live MARKET order in this cycle rather
    # than waiting for that next candle to close (which would be one bar late).
    pending_entry_signal = (
        runner.state.position_state == "pending_entry"
        and runner.state.pending_order is not None
        and runner.state.pending_order.order_type == "entry"
        and any(event.startswith("ENTRY_SIGNAL") for event in events)
    )
    if pending_entry_signal:
        pending = runner.state.pending_order
        next_open_ts = latest.timestamp + timedelta(milliseconds=INTERVAL_MS)
        runner.state.open_position = OpenPosition(
            entry_bar_ts=next_open_ts,
            entry_price=pending.intended_price,
            actual_frac=pending.actual_frac,
            alpha_stop_level=pending.intended_price * (1 - SOURCE_CONFIG["alpha_stop_pct"]),
            catastrophe_stop_level=pending.intended_price * (1 - SOURCE_CONFIG["catastrophe_stop_pct"]),
            hold_target=SOURCE_CONFIG["hold_bars"],
            zone_id=pending.zone_id, zone_entry_number=pending.zone_entry_number,
            entry_type=pending.entry_type, intended_entry_price=pending.intended_price,
        )
        runner.state.position_state = "open"
        runner.state.pending_order = None

    entry_event = any(event.startswith("ENTRY_FILL") for event in events) or pending_entry_signal
    exit_event = any(event.startswith("TRADE_CLOSE") for event in events)
    pending_exit_signal = (
        runner.state.position_state == "pending_exit"
        and runner.state.pending_order is not None
        and runner.state.pending_order.order_type == "exit"
    )
    if entry_event:
        if not allow_entries:
            report["not_traded_opportunities"].append({"symbol": SYMBOL, "reason": "entry permission disabled"})
            runner.state.open_position = None
            runner.state.position_state = "flat"
            runner.state.pending_order = None
        else:
            # The source runner can fill and then hit a catastrophe wick in the
            # same candle. Reconstruct the transient position from its trade
            # record so the live adapter still protects and closes that fill.
            if runner.state.open_position is None:
                if not runner.trades:
                    raise RuntimeError("B_balanced_3x ENTRY_FILL has no recoverable strategy position")
                trade = runner.trades[-1]
                runner.state.open_position = OpenPosition(
                    entry_bar_ts=_dt(trade.entry_fill_ts),
                    entry_price=trade.intended_entry_price,
                    actual_frac=trade.actual_frac,
                    alpha_stop_level=trade.alpha_stop_level,
                    catastrophe_stop_level=trade.catastrophe_stop_level,
                    hold_target=trade.hold_bars_target,
                    bars_held=trade.hold_bars_actual,
                    zone_id=trade.zone_id,
                    zone_entry_number=trade.zone_entry_number,
                    entry_type=trade.entry_type,
                    intended_entry_price=trade.intended_entry_price,
                )
            equity = available
            notional = equity * D(str(SOURCE_CONFIG["base_frac"]))
            ref_price = D(str(latest.close))
            try:
                qty = _quantity_for_notional(api, notional, ref_price, available_balance=available)
                contract = api.get_contract(SYMBOL)
                planned_notional = qty * ref_price * D(str(contract["contractMultiplier"]))
                api.configure_strategy_leverage(SYMBOL, SOURCE_CONFIG["exchange_leverage"], planned_notional)
                execution["entry_in_flight"] = True
                execution["entry_attempted"] = True
                _save_execution_state(exec_path, execution)
                order = api.place_b_balanced_market_entry(SYMBOL, qty)
                if order["status"] != "FILLED":
                    if order["executedQuantity"] > 0:
                        # Match upstream LiveService: a partial/non-FILLED
                        # market entry is flattened, never promoted to a live
                        # strategy position.
                        partial_close = api.close_b_balanced_market_position(
                            SYMBOL, require_catastrophe_stop=False
                        )
                        report["closed_positions"].append({
                            "symbol": SYMBOL, "side": "LONG",
                            "exchange_result": partial_close,
                            "exit_reason": f"flatten_partial_entry_{order['status']}",
                        })
                    execution["entry_in_flight"] = False
                    _save_execution_state(exec_path, execution)
                    raise ToobitAPIError(f"B_balanced_3x entry not FILLED: {order['status']}")
                positions = [
                    row for row in api.get_futures_positions(SYMBOL, "LONG")
                    if row.get("symbol") == SYMBOL and D(str(row.get("position", "0"))) > 0
                ]
                if len(positions) != 1:
                    raise ToobitAPIError("B_balanced_3x market entry fill cannot be reconciled to one BTC long")
                row = positions[0]
                actual_qty = D(str(row["position"]))
                actual_entry = D(str(row["avgPrice"]))
                if actual_qty != order["executedQuantity"] or int(row.get("leverage", 0)) != 3:
                    raise ToobitAPIError("B_balanced_3x exchange position does not match market fill / 3x leverage")
                pos = runner.state.open_position
                pos.entry_price = float(actual_entry)
                pos.quantity_contracts = str(actual_qty)
                pos.actual_frac = float(actual_qty * actual_entry * D(str(contract["contractMultiplier"])) / equity)
                if exit_event and runner.trades:
                    # In the source runner a same-candle wick can close the
                    # simulated position immediately after ENTRY_FILL.
                    same_bar_trade = runner.trades[-1]
                    same_bar_trade.realized_fill_price = float(actual_entry)
                    intended = same_bar_trade.intended_entry_price
                    same_bar_trade.entry_slippage = (
                        (float(actual_entry) - intended) / intended if intended else 0.0
                    )
                pos.alpha_stop_level = float(actual_entry * D("0.9875"))
                pos.catastrophe_stop_level = float(actual_entry * D("0.975"))
                protected = api.place_b_balanced_catastrophe_stop(
                    SYMBOL, "LONG", actual_qty, D(str(pos.catastrophe_stop_level))
                )
                pos.catastrophe_stop_level = float(protected["effectiveStopPrice"])
                execution["stop_order_id"] = protected["order"].get("orderId")
                execution["halted"] = False
                execution["halt_reason"] = ""
                report["opened_positions"].append({
                    "symbol": SYMBOL, "side": "LONG", "quantity": str(actual_qty),
                    "entry_price": str(actual_entry), "notional_usdt": str(notional),
                    "notional_fraction": "2x", "exchange_leverage": "3x",
                    "alpha_stop": str(pos.alpha_stop_level),
                    "catastrophe_stop": str(pos.catastrophe_stop_level),
                    "catastrophe_stop_verified": True,
                })
            except Exception as exc:
                # A position may have filled before a later verification failed.
                try:
                    current = [
                        row for row in api.get_futures_positions(SYMBOL, "LONG")
                        if D(str(row.get("position", "0"))) > 0
                    ]
                except Exception as reconcile_error:
                    execution["halted"] = True
                    execution["halt_reason"] = (
                        f"entry outcome cannot be reconciled: {type(reconcile_error).__name__}: {reconcile_error}; "
                        f"original={exc}"
                    )
                    _save_execution_state(exec_path, execution)
                    raise RuntimeError(
                        "CRITICAL: B_balanced_3x entry outcome is ambiguous; no retry is permitted"
                    ) from reconcile_error
                if current:
                    preflight_conflict = any(token in str(exc) for token in (
                        "BTC position already exists",
                        "BTC regular orders already exist",
                        "BTC conditional orders already exist",
                    ))
                    if preflight_conflict:
                        execution["entry_in_flight"] = False
                        execution["halted"] = True
                        execution["halt_reason"] = (
                            "Unowned BTC account activity appeared during B_balanced_3x entry preflight; "
                            "position/order left untouched for manual reconciliation"
                        )
                        _save_execution_state(exec_path, execution)
                        raise RuntimeError(execution["halt_reason"]) from exc
                    try:
                        # Cancel any remaining BTC entry order before flattening
                        # a partial fill; never leave an unfilled remainder live.
                        pending_orders = api.get_open_regular_orders(SYMBOL)
                        for pending in pending_orders:
                            if not str(pending.get("clientOrderId", "")).startswith("b3x-entry-"):
                                raise ToobitAPIError(
                                    "Unowned/manual BTC order found during partial-entry recovery; left untouched"
                                )
                            if not pending.get("orderId"):
                                raise ToobitAPIError("B_balanced_3x entry order lacks orderId during partial-entry recovery")
                            api.cancel_regular_order(order_id=str(pending["orderId"]))
                        remaining_orders = api.get_open_regular_orders(SYMBOL)
                        if remaining_orders:
                            qty_live = D(str(current[0]["position"]))
                            entry_live = D(str(current[0]["avgPrice"]))
                            try:
                                protected = api.place_b_balanced_catastrophe_stop(
                                    SYMBOL, "LONG", qty_live, entry_live * D("0.975")
                                )
                                execution["stop_order_id"] = protected["order"].get("orderId")
                            finally:
                                execution["halted"] = True
                                execution["halt_reason"] = (
                                    "BTC entry remainder cancellation is unconfirmed; "
                                    "position is halted for manual reconciliation"
                                )
                                _save_execution_state(exec_path, execution)
                            raise RuntimeError(execution["halt_reason"])
                        emergency = api.close_b_balanced_market_position(
                            SYMBOL, require_catastrophe_stop=False
                        )
                        report["closed_positions"].append({
                            "symbol": SYMBOL, "side": "LONG",
                            "exchange_result": emergency,
                            "exit_reason": "emergency_close_after_entry_protection_failure",
                        })
                        runner.state.open_position = None
                        runner.state.position_state = "flat"
                        runner.state.pending_order = None
                        execution["stop_order_id"] = None
                        execution["entry_in_flight"] = False
                        execution["entry_attempted"] = False
                    except Exception as close_error:
                        protection_error = None
                        try:
                            current_qty = D(str(current[0]["position"]))
                            current_entry = D(str(current[0]["avgPrice"]))
                            active_stops = api.get_open_algo_orders(SYMBOL, stop_category="STOP")
                            if not active_stops:
                                protected = api.place_b_balanced_catastrophe_stop(
                                    SYMBOL, "LONG", current_qty, current_entry * D("0.975")
                                )
                                execution["stop_order_id"] = protected["order"].get("orderId")
                        except Exception as protect_error:
                            protection_error = protect_error
                        execution["halted"] = True
                        execution["halt_reason"] = (
                            f"entry/protection failure with BTC exposure; emergency close failed: "
                            f"{type(close_error).__name__}: {close_error}; "
                            f"stop_recovery_error={protection_error}; original={exc}"
                        )
                        execution["live_quantity"] = str(current[0]["position"])
                        execution["live_entry_price"] = str(current[0]["avgPrice"])
                        execution["live_catastrophe_level"] = str(D(str(current[0]["avgPrice"])) * D("0.975"))
                        _save_execution_state(exec_path, execution)
                        raise RuntimeError(
                            f"CRITICAL: B_balanced_3x exposure remains after failed protection and emergency close: {close_error}"
                        ) from close_error
                else:
                    if execution.get("entry_in_flight"):
                        execution["halted"] = True
                        execution["halt_reason"] = (
                            f"market entry submission is ambiguous and no position is visible: "
                            f"{type(exc).__name__}: {exc}"
                        )
                        _save_execution_state(exec_path, execution)
                        raise RuntimeError(
                            "CRITICAL: B_balanced_3x market entry may have been accepted; manual reconciliation required"
                        ) from exc
                    # No order was submitted or the exchange confirmed zero fill.
                    runner.state.open_position = None
                    runner.state.position_state = "flat"
                    runner.state.pending_order = None
                    if runner.state.current_zone:
                        runner.state.current_zone.entry_count = max(0, runner.state.current_zone.entry_count - 1)
                    report["not_traded_opportunities"].append({
                        "symbol": SYMBOL,
                        "reason": f"Entry not completed: {type(exc).__name__}: {str(exc)[:180]}",
                    })
    if (exit_event or pending_exit_signal) and allow_exits:
        pending_reason = (
            runner.state.pending_order.reason
            if pending_exit_signal and runner.state.pending_order else None
        )
        close = api.close_b_balanced_market_position(SYMBOL, require_catastrophe_stop=True)
        actual_exit = D(str(close.get("averageFillPrice", "0")))
        if not actual_exit.is_finite() or actual_exit <= 0:
            raise ToobitAPIError("B_balanced_3x close has no verified average fill price")
        if pending_exit_signal:
            pos = runner.state.open_position
            if pos is None:
                raise RuntimeError("B_balanced_3x pending exit has no owned open position")
            exit_ts = latest.timestamp + timedelta(milliseconds=INTERVAL_MS)
            synthetic = MarketBar(
                exit_ts, float(actual_exit), float(actual_exit), float(actual_exit),
                float(actual_exit), 0.0,
            )
            runner._close_position(synthetic, float(actual_exit), pending_reason or "strategy_exit", [])
        report["closed_positions"].append({
            "symbol": SYMBOL, "side": "LONG", "exchange_result": close,
            "exit_reason": pending_reason or next(
                (x for x in events if x.startswith("TRADE_CLOSE")), "strategy_exit"
            ),
        })
        if runner.trades:
            trade = runner.trades[-1]
            intended_exit = D(str(trade.exit_price))
            actual_entry = D(str(trade.realized_fill_price))
            trade.exit_slippage = float(
                (actual_exit - intended_exit) / intended_exit if intended_exit > 0 else D("0")
            )
            trade.exit_price = float(actual_exit)
            trade.exit_fill_ts = datetime.now(timezone.utc).isoformat()
            trade.gross_pnl = float(
                (actual_exit - actual_entry) / actual_entry * D(str(trade.actual_frac))
            )
            trade.net_pnl = trade.gross_pnl + trade.funding_pnl + trade.cost_pnl
        runner.state.open_position = None
        runner.state.position_state = "flat"
        runner.state.pending_order = None
        execution["stop_order_id"] = None
    elif (exit_event or pending_exit_signal) and not allow_exits:
        raise RuntimeError("B_balanced_3x exit event occurred while exits are disabled")

    runner.save(state_path)
    if report["opened_positions"] or report["closed_positions"]:
        execution["entry_in_flight"] = False
        execution["entry_attempted"] = False
    elif runner.state.position_state == "flat" and not execution.get("entry_in_flight"):
        execution["entry_attempted"] = False
    _save_execution_state(exec_path, execution)
    report["position_state"] = runner.state.position_state
    report["open_position_count"] = 1 if runner.state.position_state in {"open", "pending_exit"} else 0
    return report


register_strategy(STRATEGY_ID, execute)
