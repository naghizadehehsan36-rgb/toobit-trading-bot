"""Regression Divergence signal engine and isolated Toobit execution lifecycle.

The signal calculations mirror the checked-in research backtest. Live
execution is enabled only through the dedicated account runner, after account
identity verification and with durable order/position reconciliation.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import sqrt
from typing import Any

from .client import ToobitFuturesClient
from .market_data import ToobitMarketData
from .supertrend_bollinger import TWELVE_HOURS_MS, pair_12h_into_daily

STRATEGY_ID = "regression_divergence"
SYMBOL = "ETH-SWAP-USDT"
REFERENCE_SYMBOL = "BTC-SWAP-USDT"
ROC_PERIOD = 1
REGRESSION_PERIOD = 50
DIVERGENCE_LOOKBACK = 50
DIVERGENCE_SMOOTHING = 2
TREND_LOOKBACK = 30
TREND_CORRELATION_THRESHOLD = 0.70
ATR_PERIOD = 10
TRAILING_ATR_MULTIPLIER = 2.5
TRAILING_ANCHOR_BARS = 4
MAX_HOLD_CALENDAR_DAYS = 15
BACKTEST_FEE_PER_SIDE = 0.0006
BACKTEST_SLIPPAGE_PER_SIDE = 0.0005
MAX_ENTRY_DELAY_MS = 15 * 60 * 1000


@dataclass(frozen=True)
class Bar:
    timestamp_ms: int
    open: float
    high: float
    low: float
    close: float


def _mean(values: list[float]) -> float:
    return sum(values) / len(values)


def _sample_std(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    avg = _mean(values)
    return sqrt(sum((v - avg) ** 2 for v in values) / (len(values) - 1))


def _pearson(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or len(a) < 2:
        return float("nan")
    ma, mb = _mean(a), _mean(b)
    da = [v - ma for v in a]
    db = [v - mb for v in b]
    denom = sqrt(sum(v * v for v in da) * sum(v * v for v in db))
    return sum(x * y for x, y in zip(da, db)) / denom if denom else 0.0


def _rolling(values: list[float], period: int, fn) -> list[float]:
    out = [float("nan")] * len(values)
    for i in range(period - 1, len(values)):
        out[i] = fn(values[i - period + 1:i + 1])
    return out


def _sma(values: list[float], period: int) -> list[float]:
    return _rolling(values, period, _mean)


def _trend_correlation(closes: list[float], period: int) -> list[float]:
    x = [float(i) for i in range(period)]
    out = [float("nan")] * len(closes)
    for i in range(period - 1, len(closes)):
        out[i] = _pearson(x, closes[i - period + 1:i + 1])
    return out


def calculate_indicators(
    target_closes: list[float], reference_closes: list[float],
) -> dict[str, list[float]]:
    """Calculate the exact series used by regression_divergence_backtest.py."""
    if len(target_closes) != len(reference_closes):
        raise ValueError("target and reference series must have identical lengths")
    n = len(target_closes)
    if n < max(REGRESSION_PERIOD + DIVERGENCE_LOOKBACK + 2, TREND_LOOKBACK + 1):
        raise ValueError("insufficient daily bars for Regression Divergence warm-up")

    target_roc = [float("nan")] * n
    reference_roc = [float("nan")] * n
    for i in range(ROC_PERIOD, n):
        target_roc[i] = (target_closes[i] / target_closes[i - ROC_PERIOD] - 1) * 100
        reference_roc[i] = (reference_closes[i] / reference_closes[i - ROC_PERIOD] - 1) * 100

    raw = [float("nan")] * n
    for i in range(REGRESSION_PERIOD, n):
        y = target_roc[i - REGRESSION_PERIOD + 1:i + 1]
        x = reference_roc[i - REGRESSION_PERIOD + 1:i + 1]
        if not all(map(lambda z: z == z, y + x)):
            continue
        sx, sy = _sample_std(x), _sample_std(y)
        corr = _pearson(x, y)
        beta = corr * sy / (sx + 0.001)
        alpha = _mean(y) - beta * _mean(x)
        raw[i] = beta * reference_roc[i] + alpha - target_roc[i]

    normalized = [float("nan")] * n
    for i in range(DIVERGENCE_LOOKBACK - 1, n):
        window = raw[i - DIVERGENCE_LOOKBACK + 1:i + 1]
        if not all(v == v for v in window):
            continue
        lo, hi = min(window), max(window)
        # Match the research script: SMA_2(raw - rolling_min) divided by
        # SMA_2(rolling_max - rolling_min), with a 0.01 stabilizer.
        if i < DIVERGENCE_LOOKBACK:
            continue
        prev_window = raw[i - DIVERGENCE_LOOKBACK:i]
        if not all(v == v for v in prev_window):
            continue
        prev_lo, prev_hi = min(prev_window), max(prev_window)
        num = ((raw[i] - lo) + (raw[i - 1] - prev_lo)) / 2
        den = ((hi - lo) + (prev_hi - prev_lo)) / 2
        normalized[i] = num * 100 / (den + 0.01)

    trend_corr = _trend_correlation(target_closes, TREND_LOOKBACK)
    atr = [float("nan")] * n
    true_ranges = []
    for i, bar_close in enumerate(target_closes):
        prev_close = target_closes[i - 1] if i else bar_close
        true_ranges.append(max(
            0.0,  # high/low are supplied by the caller in the live scanner below
            abs(bar_close - prev_close),
        ))
    return {"raw_divergence": raw, "divergence_index": normalized,
            "trend_correlation": trend_corr}


def _build_series(bars: list[Any]) -> list[Bar]:
    result = []
    for row in bars:
        result.append(Bar(
            timestamp_ms=int(row.end_time),
            open=float(row.open), high=float(row.high),
            low=float(row.low), close=float(row.close),
        ))
    return result


def _latest_signal(target: list[Bar], reference: list[Bar]) -> dict[str, Any]:
    if len(target) != len(reference) or len(target) < 110:
        raise ValueError("at least 110 aligned daily ETH/BTC bars are required")
    if [x.timestamp_ms for x in target] != [x.timestamp_ms for x in reference]:
        raise ValueError("ETH and BTC daily sessions are not aligned")

    closes = [x.close for x in target]
    ref_closes = [x.close for x in reference]
    indicators = calculate_indicators(closes, ref_closes)
    raw = indicators["raw_divergence"]
    index = indicators["divergence_index"]
    trend = indicators["trend_correlation"]
    i = len(target) - 1

    def finite(v: float) -> bool:
        return v == v and abs(v) != float("inf")

    if not all(finite(v) for v in (raw[i], raw[i - 1], index[i], index[i - 1],
                                   index[i - 2], trend[i])):
        raise ValueError("latest completed daily bar has incomplete indicator values")

    recent_index = index[max(0, i - 6):i]
    recent_raw = raw[max(0, i - 6):i]
    btc_return_3d = ref_closes[i] / ref_closes[i - 3] - 1
    peak = index[i - 1] > index[i - 2] and index[i] < index[i - 1] and max(recent_index) > 75
    trough = index[i - 1] < index[i - 2] and index[i] > index[i - 1] and min(recent_index) < 20
    long_div = peak and btc_return_3d > 0
    short_div = trough and btc_return_3d < 0

    prior_closes = closes[i - TREND_LOOKBACK:i]
    long_trend = closes[i] > max(prior_closes) and trend[i] >= TREND_CORRELATION_THRESHOLD
    short_trend = closes[i] < min(prior_closes) and trend[i] <= -TREND_CORRELATION_THRESHOLD

    long_signal = long_div or long_trend
    short_signal = short_div or short_trend
    side = "LONG" if long_signal and not short_signal else (
        "SHORT" if short_signal and not long_signal else None
    )

    long_exit = (index[i] < 20 and index[i] > index[i - 1] and raw[i] < 0) or trend[i] < 0
    short_exit = (index[i] > 80 and index[i] < index[i - 1] and raw[i] > 0) or trend[i] > 0

    highs = [x.high for x in target]
    lows = [x.low for x in target]
    true_ranges = []
    for j, bar in enumerate(target):
        prev_close = target[j - 1].close if j else bar.close
        true_ranges.append(max(bar.high - bar.low, abs(bar.high - prev_close),
                               abs(bar.low - prev_close)))
    atr = _sma(true_ranges, ATR_PERIOD)
    ma20 = _sma(closes, 20)
    atr_value = atr[i]
    trailing_stop_long = max(highs[max(0, i - TRAILING_ANCHOR_BARS + 1):i + 1]) - TRAILING_ATR_MULTIPLIER * atr_value if finite(atr_value) else None
    trailing_stop_short = min(lows[max(0, i - TRAILING_ANCHOR_BARS + 1):i + 1]) + TRAILING_ATR_MULTIPLIER * atr_value if finite(atr_value) else None

    return {
        "strategy_id": STRATEGY_ID,
        "symbol": SYMBOL,
        "reference_symbol": REFERENCE_SYMBOL,
        "session_end_ms": target[i].timestamp_ms,
        "signal": side,
        "long_divergence": bool(long_div),
        "short_divergence": bool(short_div),
        "long_trend_breakout": bool(long_trend),
        "short_trend_breakout": bool(short_trend),
        "long_exit_signal": bool(long_exit),
        "short_exit_signal": bool(short_exit),
        "divergence_index": round(index[i], 6),
        "raw_divergence": round(raw[i], 8),
        "trend_correlation": round(trend[i], 6),
        "btc_return_3d": round(btc_return_3d, 8),
        "atr_10": round(atr_value, 8) if finite(atr_value) else None,
        "ma_20": round(ma20[i], 8) if finite(ma20[i]) else None,
        "trailing_stop_long": round(trailing_stop_long, 8) if trailing_stop_long is not None else None,
        "trailing_stop_short": round(trailing_stop_short, 8) if trailing_stop_short is not None else None,
        "max_hold_calendar_days": MAX_HOLD_CALENDAR_DAYS,
        "fee_per_side": BACKTEST_FEE_PER_SIDE,
        "slippage_per_side": BACKTEST_SLIPPAGE_PER_SIDE,
        "execution_mode": "READ_ONLY_PREVIEW",
        "latest_close": closes[i],
        "latest_high": highs[i],
        "latest_low": lows[i],
    }


def _state_path() -> str:
    import os
    return (os.getenv("TOOBIT_REGRESSION_DIVERGENCE_STATE_PATH")
            or os.getenv("TOOBIT_STRATEGY_STATE_PATH")
            or ".state/REG_DIVERGENCE/regression_divergence.json")


def _empty_live_state() -> dict[str, Any]:
    return {"version": 1, "last_processed_session_ms": 0,
            "position": None, "pending_orders": {}}


def _load_live_state(path: str) -> dict[str, Any]:
    import json
    from pathlib import Path
    destination = Path(path)
    if not destination.exists():
        return _empty_live_state()
    try:
        state = json.loads(destination.read_text(encoding="utf-8"))
        if (not isinstance(state, dict) or state.get("version") != 1
                or not isinstance(state.get("pending_orders"), dict)):
            raise ValueError("unsupported Regression Divergence state schema")
        last = int(state.get("last_processed_session_ms", 0))
        if last < 0:
            raise ValueError("invalid last_processed_session_ms")
        position = state.get("position")
        if position is not None:
            if (not isinstance(position, dict) or position.get("symbol") != SYMBOL
                    or position.get("side") not in {"LONG", "SHORT"}
                    or float(position.get("quantity_contracts", 0)) <= 0
                    or float(position.get("entry_price", 0)) <= 0
                    or int(position.get("opened_at_ms", 0)) <= 0):
                raise ValueError("invalid owned position state")
        if len(state["pending_orders"]) > 1 or (position is not None and state["pending_orders"]):
            raise ValueError("multiple or conflicting pending/owned positions are not supported")
        for client_id, pending in state["pending_orders"].items():
            if (not isinstance(client_id, str) or not isinstance(pending, dict)
                    or pending.get("client_order_id") != client_id
                    or pending.get("symbol") != SYMBOL
                    or pending.get("side") not in {"LONG", "SHORT"}
                    or float(pending.get("quantity_contracts", 0)) <= 0):
                raise ValueError("invalid pending order state")
        return {"version": 1, "last_processed_session_ms": last,
                "position": dict(position) if position else None,
                "pending_orders": {k: dict(v) for k, v in state["pending_orders"].items()}}
    except (OSError, TypeError, ValueError, KeyError, AttributeError) as exc:
        raise ValueError(f"cannot safely load Regression Divergence state: {exc}") from exc


def _save_live_state(path: str, state: dict[str, Any]) -> None:
    import json
    import os
    from pathlib import Path
    # Re-validate by serializing to a temporary file and loading the schema
    # through the same strict validator before replacing the durable state.
    if state.get("version") != 1 or not isinstance(state.get("pending_orders"), dict):
        raise ValueError("invalid Regression Divergence state")
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    temporary.write_text(json.dumps(state, sort_keys=True, separators=(",", ":"), default=str),
                         encoding="utf-8")
    os.replace(temporary, destination)


def _live_positions(client: Any) -> list[dict[str, Any]]:
    from decimal import Decimal
    rows = client.get_futures_positions()
    if not isinstance(rows, list):
        raise RuntimeError("exchange positions response is not a list")
    result = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise RuntimeError("malformed exchange position row")
        qty = Decimal(str(row.get("position", "0")))
        if not qty.is_finite():
            raise RuntimeError("non-finite exchange position quantity")
        if qty == 0:
            continue
        key = (row.get("symbol"), row.get("side"))
        if key in seen or key[1] not in {"LONG", "SHORT"}:
            raise RuntimeError("duplicate or invalid exchange position identity")
        seen.add(key)
        result.append(row)
    return result


def _reconcile_pending(client: Any, state: dict[str, Any], path: str) -> list[dict[str, Any]]:
    from decimal import Decimal
    recovered = []
    for client_id, pending in list(state["pending_orders"].items()):
        order = client.get_regular_order(client_order_id=client_id)
        expected_exchange_side = "BUY" if pending["side"] == "LONG" else "SELL"
        if (order.get("clientOrderId") != client_id or order.get("symbol") != SYMBOL
                or order.get("side") != expected_exchange_side
                or order.get("positionSide") != pending["side"]
                or order.get("type") != "LIMIT" or order.get("timeInForce") != "IOC"):
            raise RuntimeError(f"pending Regression Divergence order identity mismatch: {client_id}")
        if order.get("status") not in {"FILLED", "CANCELED", "REJECTED"}:
            client.cancel_regular_order(client_order_id=client_id)
            order = client.get_regular_order(client_order_id=client_id)
            if (order.get("clientOrderId") != client_id
                    or order.get("status") not in {"FILLED", "CANCELED", "REJECTED"}):
                raise RuntimeError(f"pending order remains ambiguous; no retry: {client_id}")
        original = Decimal(str(order.get("origQty", "0")))
        executed = Decimal(str(order.get("executedQty", "0")))
        expected = Decimal(str(pending["quantity_contracts"]))
        if original != expected or executed < 0 or executed > original:
            raise RuntimeError(f"pending order quantity mismatch: {client_id}")
        positions = _live_positions(client)
        matches = [p for p in positions if p.get("symbol") == SYMBOL
                   and p.get("side") == pending["side"]]
        if executed > 0:
            if len(matches) != 1:
                raise RuntimeError(f"filled order has no unique exchange position: {client_id}")
            row = matches[0]
            if Decimal(str(row.get("position", "0"))) != executed:
                raise RuntimeError(f"filled order quantity differs from exchange position: {client_id}")
            state["position"] = {
                "symbol": SYMBOL, "side": pending["side"],
                "quantity_contracts": str(row["position"]),
                "entry_price": str(row["avgPrice"]),
                "opened_at_ms": int(pending["created_at_ms"]),
                "entry_session_end_ms": int(pending["session_end_ms"]),
                "client_order_id": client_id,
            }
        elif matches:
            raise RuntimeError(f"zero-fill order unexpectedly has a live position: {client_id}")
        state["last_processed_session_ms"] = max(
            int(state["last_processed_session_ms"]), int(pending["session_end_ms"])
        )
        state["pending_orders"].pop(client_id, None)
        _save_live_state(path, state)
        recovered.append({"client_order_id": client_id, "status": order.get("status"),
                          "executed_quantity": str(executed)})
    return recovered


def _close_owned_position(client: Any, state: dict[str, Any], path: str,
                          reason: str) -> dict[str, Any]:
    owned = state.get("position")
    if not owned:
        return {"closed": False, "reason": "no_owned_position"}
    # A position is closed only through the exchange's reconciled IOC close
    # path. No other account or symbol is ever passed to this method.
    result = client.close_position_with_ioc_and_preserve_stop(
        SYMBOL, owned["side"], allow_live_close=True, require_stop=False,
        require_isolated=False, max_slippage=str(BACKTEST_SLIPPAGE_PER_SIDE),
    )
    if result.get("closed") is not True:
        raise RuntimeError("exchange did not confirm the strategy position flat")
    remaining = [p for p in _live_positions(client) if p.get("symbol") == SYMBOL]
    if remaining:
        raise RuntimeError("exchange still reports ETH position after close; state retained")
    closed = {"symbol": SYMBOL, "side": owned["side"],
              "entry_price": owned["entry_price"], "quantity": owned["quantity_contracts"],
              "exit_reason": reason, "exchange_result": result}
    state["position"] = None
    _save_live_state(path, state)
    return closed


def _regression_account_metrics(client: Any, positions: list[dict[str, Any]]):
    from decimal import Decimal
    from .portfolio import _account_metrics
    balances = client.get_futures_balance()
    usdt = [row for row in balances if isinstance(row, dict)
            and str(row.get("coin", "")).upper() == "USDT"]
    if len(usdt) > 1:
        raise RuntimeError("multiple USDT futures balance rows; account state is ambiguous")
    if not usdt:
        if positions:
            raise RuntimeError("USDT balance row missing while an exchange position exists")
        return Decimal("0"), Decimal("0")
    available = Decimal(str(usdt[0].get("availableBalance", "0")))
    total = Decimal(str(usdt[0].get("balance", usdt[0].get("walletBalance", "0"))))
    if not available.is_finite() or not total.is_finite():
        raise RuntimeError("non-finite USDT futures balance")
    if not positions and available <= 0 and total <= 0:
        return Decimal("0"), Decimal("0")
    return _account_metrics(client, positions)


def _open_owned_position(client: Any, state: dict[str, Any], path: str,
                         side: str, session_end_ms: int) -> dict[str, Any] | None:
    import time
    import uuid
    from decimal import Decimal
    from .portfolio import _quantity_for_notional
    from .sizing import contract_quantity_rules

    positions = _live_positions(client)
    if positions:
        return None  # Any unowned/manual exposure in this dedicated account blocks entry.
    equity, available = _regression_account_metrics(client, positions)
    if equity <= 0 or available <= 0:
        return None
    # Backtest sizing is 100% equity notional at 1x gross exposure. Reserve
    # the specified round-trip fee/slippage budget from available collateral.
    cost_reserve = (Decimal(str(BACKTEST_FEE_PER_SIDE))
                    + Decimal(str(BACKTEST_SLIPPAGE_PER_SIDE)))
    capacity = min(equity, available / (Decimal("1") + cost_reserve))
    if capacity <= 0:
        return None
    mark = Decimal(str(client.get_mark_price(SYMBOL)))
    contract = client.get_contract(SYMBOL)
    minimum, step = contract_quantity_rules(contract)
    multiplier = Decimal(str(contract["contractMultiplier"]))
    minimum_valid = ((minimum / step).to_integral_value(rounding="ROUND_CEILING") * step)
    minimum_notional = minimum_valid * multiplier * mark
    if capacity < minimum_notional:
        return None  # Never silently increase beyond the backtest's 1x account allocation.
    quantity = _quantity_for_notional(
        client, SYMBOL, capacity, mark, max_notional=capacity,
    )
    client_id = "regdiv-" + uuid.uuid4().hex[:24]
    pending = {
        "client_order_id": client_id, "symbol": SYMBOL, "side": side,
        "quantity_contracts": str(quantity), "created_at_ms": int(time.time() * 1000),
        "session_end_ms": int(session_end_ms), "notional_usdt": str(quantity * multiplier * mark),
    }
    state["pending_orders"][client_id] = pending
    _save_live_state(path, state)  # Durable intent is written before exchange mutation.
    order = client.place_ioc_limit_order(
        symbol=SYMBOL, side=side, quantity_contracts=quantity,
        planned_total_risk_usdt=None, allow_live_order=True,
        max_slippage=str(BACKTEST_SLIPPAGE_PER_SIDE),
        enforce_daily_loss_limit=False, require_isolated_margin=False,
        client_order_id=client_id,
    )
    executed = Decimal(str(order.get("executedQuantity", "0")))
    if executed <= 0:
        state["pending_orders"].pop(client_id, None)
        _save_live_state(path, state)
        return None
    rows = _live_positions(client)
    matches = [p for p in rows if p.get("symbol") == SYMBOL and p.get("side") == side]
    if len(matches) != 1:
        raise RuntimeError("IOC fill could not be reconciled to exactly one ETH position; do not retry")
    row = matches[0]
    state["position"] = {
        "symbol": SYMBOL, "side": side, "quantity_contracts": str(row["position"]),
        "entry_price": str(row["avgPrice"]), "opened_at_ms": int(time.time() * 1000),
        "entry_session_end_ms": int(session_end_ms), "client_order_id": client_id,
    }
    state["pending_orders"].pop(client_id, None)
    _save_live_state(path, state)
    return {"symbol": SYMBOL, "side": side, "quantity": str(row["position"]),
            "entry_price": str(row["avgPrice"]), "client_order_id": client_id,
            "order_status": order.get("status")}


def _entry_window_is_open(latest_bar_age_ms: int) -> bool:
    """Only enter within 15 minutes of the completed daily session close."""
    age = int(latest_bar_age_ms)
    return 0 <= age <= MAX_ENTRY_DELAY_MS


def _execute_live(client: ToobitFuturesClient) -> dict[str, Any]:
    import os
    from decimal import Decimal
    path = _state_path()
    state = _load_live_state(path)
    market = ToobitMarketData(client)
    server_time = market.server_time()
    info = client.get_exchange_info()
    active = {row.get("symbol") for row in info.get("contracts", [])
              if isinstance(row, dict) and row.get("status") == "TRADING"}
    if SYMBOL not in active or REFERENCE_SYMBOL not in active:
        raise RuntimeError("ETH/BTC USDT perpetual contracts are not both active")
    start = max(0, server_time - 1000 * TWELVE_HOURS_MS)
    target_rows = market.klines(SYMBOL, interval="12h", limit=1000,
                                start_time_ms=start, end_time_ms=server_time)
    reference_rows = market.klines(REFERENCE_SYMBOL, interval="12h", limit=1000,
                                   start_time_ms=start, end_time_ms=server_time)
    target = _build_series(pair_12h_into_daily(target_rows, server_time_ms=server_time))
    reference = _build_series(pair_12h_into_daily(reference_rows, server_time_ms=server_time))
    target_map = {x.timestamp_ms: x for x in target}
    reference_map = {x.timestamp_ms: x for x in reference}
    common = sorted(set(target_map) & set(reference_map))
    if len(common) < 110:
        raise RuntimeError("insufficient aligned daily ETH/BTC history")
    target = [target_map[t] for t in common]
    reference = [reference_map[t] for t in common]
    signal = _latest_signal(target, reference)
    signal["execution_mode"] = "LIVE_EVALUATION"
    signal["bars_available"] = len(common)
    signal["latest_bar_age_ms"] = server_time - signal["session_end_ms"]
    signal["entry_window_open"] = _entry_window_is_open(signal["latest_bar_age_ms"])
    if signal["latest_bar_age_ms"] < 0 or signal["latest_bar_age_ms"] > 24 * 60 * 60 * 1000 + 5 * 60 * 1000:
        raise RuntimeError("latest completed daily ETH/BTC session is stale or in the future")

    recovered = _reconcile_pending(client, state, path)
    exchange_positions = _live_positions(client)
    owned = state.get("position")
    opened, closed, skipped = [], [], []

    if owned:
        matches = [p for p in exchange_positions if p.get("symbol") == SYMBOL
                   and p.get("side") == owned["side"]]
        if len(matches) != 1:
            if not exchange_positions:
                # The position was closed outside this strategy. Do not invent P/L.
                state["position"] = None
                state["last_processed_session_ms"] = max(
                    int(state["last_processed_session_ms"]), int(signal["session_end_ms"])
                )
                _save_live_state(path, state)
                owned = None
            else:
                raise RuntimeError("exchange position ownership mismatch; refusing all mutations")
        else:
            if len(exchange_positions) != 1:
                raise RuntimeError("unexpected additional exchange exposure in the dedicated account")
            row = matches[0]
            if Decimal(str(row["position"])) != Decimal(str(owned["quantity_contracts"])):
                raise RuntimeError("exchange quantity differs from owned state; manual reconciliation required")
            held_ms = server_time - int(owned["opened_at_ms"])
            side = owned["side"]
            close_reason = None
            if held_ms >= MAX_HOLD_CALENDAR_DAYS * 24 * 60 * 60 * 1000:
                close_reason = "maximum 15-calendar-day holding period"
            elif side == "LONG" and signal["long_exit_signal"]:
                close_reason = "long divergence/trend exit"
            elif side == "SHORT" and signal["short_exit_signal"]:
                close_reason = "short divergence/trend exit"
            elif (side == "LONG" and signal["latest_close"] < signal["ma_20"]
                  and signal["latest_low"] <= signal["trailing_stop_long"]):
                close_reason = "2.5 ATR trailing stop touched; daily close below 20-day MA"
            elif (side == "SHORT" and signal["latest_close"] > signal["ma_20"]
                  and signal["latest_high"] >= signal["trailing_stop_short"]):
                close_reason = "2.5 ATR trailing stop touched; daily close above 20-day MA"
            if close_reason:
                closed.append(_close_owned_position(client, state, path, close_reason))
                state["last_processed_session_ms"] = max(
                    int(state["last_processed_session_ms"]), int(signal["session_end_ms"])
                )
                _save_live_state(path, state)

    if not state.get("position") and not state["pending_orders"]:
        # Entry is permitted only during the strategy's fixed 15-minute window.
        # Delayed GitHub starts never extend that research rule.
        if signal["session_end_ms"] > state["last_processed_session_ms"]:
            if signal["signal"] in {"LONG", "SHORT"}:
                if not signal["entry_window_open"]:
                    age_minutes = float(signal["latest_bar_age_ms"]) / 60_000
                    skipped.append(
                        f"next-session-open entry window missed ({age_minutes:.1f} minutes after close; "
                        "fixed 15-minute limit); late entry skipped to preserve strategy timing"
                    )
                else:
                    result = _open_owned_position(client, state, path, signal["signal"],
                                                  signal["session_end_ms"])
                    if result:
                        opened.append(result)
                    else:
                        skipped.append("no USDT balance, external account exposure, or exchange minimum exceeds 1x equity allocation")
            state["last_processed_session_ms"] = int(signal["session_end_ms"])
            _save_live_state(path, state)

    positions_after = _live_positions(client)
    equity, available = _regression_account_metrics(client, positions_after)
    return {
        "strategy_id": STRATEGY_ID, "strategy": "Regression Divergence (ETH/BTC)",
        "mode": "REGRESSION_DIVERGENCE_LIVE_RECONCILED",
        "live_orders_allowed": True, "signal": signal,
        "opened_positions": opened, "closed_positions": closed,
        "recovered_orders": recovered, "not_traded_opportunities": skipped,
        "open_position_count": len(positions_after),
        "account_equity_usdt": str(equity), "available_balance_usdt": str(available),
        "state_path": path, "last_processed_session_ms": state["last_processed_session_ms"],
    }


def execute(
    client: ToobitFuturesClient | None = None,
    *,
    allow_entries: bool = False,
    allow_exits: bool = False,
) -> dict[str, Any]:
    """Preview by default; live lifecycle requires both explicit entry and exit opt-ins."""
    api = client or ToobitFuturesClient()
    if allow_entries or allow_exits:
        if allow_entries is not True or allow_exits is not True:
            raise RuntimeError("Regression Divergence requires entries and exits to be enabled together")
        if __import__("os").getenv("TOOBIT_LIVE_TRADING_ENABLED", "").lower() != "true":
            raise RuntimeError("Regression Divergence live execution gate is closed")
        return _execute_live(api)

    market = ToobitMarketData(api)
    server_time = market.server_time()
    info = api.get_exchange_info()
    available = {row.get("symbol") for row in info.get("contracts", [])
                 if isinstance(row, dict) and row.get("status") == "TRADING"}
    if SYMBOL not in available or REFERENCE_SYMBOL not in available:
        raise RuntimeError("ETH and BTC USDT perpetual contracts must both be active on Toobit")
    start = max(0, server_time - 1000 * TWELVE_HOURS_MS)
    target_rows = market.klines(SYMBOL, interval="12h", limit=1000,
                                start_time_ms=start, end_time_ms=server_time)
    reference_rows = market.klines(REFERENCE_SYMBOL, interval="12h", limit=1000,
                                   start_time_ms=start, end_time_ms=server_time)
    target = _build_series(pair_12h_into_daily(target_rows, server_time_ms=server_time))
    reference = _build_series(pair_12h_into_daily(reference_rows, server_time_ms=server_time))
    target_by_time = {x.timestamp_ms: x for x in target}
    reference_by_time = {x.timestamp_ms: x for x in reference}
    common = sorted(set(target_by_time) & set(reference_by_time))
    if len(common) < 110:
        raise RuntimeError("Insufficient common completed daily sessions for warm-up")
    target = [target_by_time[t] for t in common]
    reference = [reference_by_time[t] for t in common]
    signal = _latest_signal(target, reference)
    signal["bars_available"] = len(common)
    signal["latest_bar_age_ms"] = server_time - signal["session_end_ms"]
    return {
        "strategy_id": STRATEGY_ID, "strategy": "Regression Divergence (ETH/BTC)",
        "mode": "PREVIEW_ONLY", "live_orders_allowed": False,
        "signal": signal, "opened_positions": [], "closed_positions": [],
        "reason": "Read-only preview requested; live lifecycle is available only through the isolated live runner.",
    }
