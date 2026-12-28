"""Isolated Fibonacci + Supply/Demand + Anchored VWAP research strategy.

All pivots are confirmed only after RIGHT_BARS completed candles. Signals use
closed candles and enter at the next candle open. This module never feeds the
live MATH FLOW signal engine.
"""
from datetime import datetime, timezone

from app.quant_engine import atr

MIN_BARS = 220
HORIZON = 48
LEFT_BARS = 3
RIGHT_BARS = 3
MIN_IMPULSE_ATR = 2.5
FIB_ENTRY_LOW = 0.50
FIB_ENTRY_HIGH = 0.786
TP1_R = 1.5
TP2_R = 2.5
DEFAULT_COST_R = 0.05


def _confirmed_pivots(bars, left=LEFT_BARS, right=RIGHT_BARS):
    """Return pivot events at their confirmation bar, never at the hindsight pivot bar."""
    events = [[] for _ in bars]
    for confirm_i in range(left + right, len(bars)):
        pivot_i = confirm_i - right
        window = bars[pivot_i-left:pivot_i+right+1]
        candidate = bars[pivot_i]
        highs = [x["high"] for x in window]
        lows = [x["low"] for x in window]
        # Strict uniqueness avoids ambiguous equal-high/equal-low pivots.
        if highs.count(candidate["high"]) == 1 and candidate["high"] == max(highs):
            events[confirm_i].append(("H", pivot_i, candidate["high"]))
        if lows.count(candidate["low"]) == 1 and candidate["low"] == min(lows):
            events[confirm_i].append(("L", pivot_i, candidate["low"]))
    return events


def _avwap(bars, anchor_i, end_i):
    """Anchored VWAP; equal-weight typical-price fallback when volume is absent."""
    pv = volume = 0.0
    for j in range(anchor_i, end_i + 1):
        bar = bars[j]
        typical = (bar["high"] + bar["low"] + bar["close"]) / 3.0
        raw_volume = bar.get("volume")
        weight = float(raw_volume) if isinstance(raw_volume, (int, float)) and raw_volume > 0 else 1.0
        pv += typical * weight
        volume += weight
    return pv / volume if volume else None


def _demand_supply_zone(bars, start_i, end_i, side):
    """Last opposing candle in the impulse leg, using only candles already closed."""
    for j in range(end_i, start_i - 1, -1):
        b = bars[j]
        if side == "BUY" and b["close"] < b["open"]:
            return b["low"], max(b["open"], b["close"])
        if side == "SELL" and b["close"] > b["open"]:
            return min(b["open"], b["close"]), b["high"]
    # If no opposing candle exists, use the origin candle's full range.
    b = bars[start_i]
    return b["low"], b["high"]


def _build_signals(bars):
    n = len(bars)
    atr_values = atr(bars, 14)
    pivot_events = _confirmed_pivots(bars)
    pivots = []
    signals = [None] * n

    for i in range(n - 1):
        for kind, pivot_i, price in pivot_events[i]:
            if pivots and pivots[-1][0] == kind:
                # Keep the more extreme same-direction pivot.
                old = pivots[-1]
                if (kind == "H" and price >= old[2]) or (kind == "L" and price <= old[2]):
                    pivots[-1] = (kind, pivot_i, price)
            else:
                pivots.append((kind, pivot_i, price))
            pivots = pivots[-4:]

        if i < MIN_BARS or atr_values[i] is None or atr_values[i] <= 0 or len(pivots) < 2:
            continue
        first, second = pivots[-2], pivots[-1]
        if second[1] >= i or i - second[1] > 48:
            continue

        side = None
        if first[0] == "L" and second[0] == "H" and second[2] > first[2]:
            side = "BUY"
            origin_i, origin, extreme = first[1], first[2], second[2]
        elif first[0] == "H" and second[0] == "L" and first[2] > second[2]:
            side = "SELL"
            origin_i, origin, extreme = first[1], first[2], second[2]
        else:
            continue

        impulse = abs(extreme - origin)
        if impulse < MIN_IMPULSE_ATR * atr_values[i]:
            continue

        fib50 = extreme - 0.50 * impulse if side == "BUY" else extreme + 0.50 * impulse
        fib618 = extreme - 0.618 * impulse if side == "BUY" else extreme + 0.618 * impulse
        fib786 = extreme - 0.786 * impulse if side == "BUY" else extreme + 0.786 * impulse
        fib_zone_low, fib_zone_high = sorted((fib50, fib786))

        zone_low, zone_high = _demand_supply_zone(bars, origin_i, second[1], side)
        # The candle must trade inside both the retracement band and the
        # mechanically identified opposing-candle supply/demand zone.
        overlap_low = max(fib_zone_low, zone_low)
        overlap_high = min(fib_zone_high, zone_high)
        if overlap_low > overlap_high:
            continue

        b = bars[i]
        touches_confluence = b["low"] <= overlap_high and b["high"] >= overlap_low
        span = max(1e-12, b["high"] - b["low"])
        close_pos = (b["close"] - b["low"]) / span
        avwap = _avwap(bars, origin_i, i)
        if side == "BUY":
            confirmed = (touches_confluence and b["close"] > b["open"]
                         and b["close"] >= fib50 and close_pos >= 0.60
                         and avwap is not None and b["close"] > avwap)
            stop = min(origin, fib786) - 0.15 * atr_values[i]
        else:
            confirmed = (touches_confluence and b["close"] < b["open"]
                         and b["close"] <= fib50 and close_pos <= 0.40
                         and avwap is not None and b["close"] < avwap)
            stop = max(origin, fib786) + 0.15 * atr_values[i]

        if not confirmed:
            continue
        entry = bars[i + 1]["open"]
        risk = entry - stop if side == "BUY" else stop - entry
        if risk <= 0 or risk > 4.0 * atr_values[i]:
            continue
        signals[i] = {
            "side": side, "entry_index": i + 1, "entry": entry, "stop": stop,
            "risk": risk, "fib50": fib50, "fib618": fib618, "fib786": fib786,
            "avwap": avwap, "origin_index": origin_i, "pivot_index": second[1],
            "zone_low": zone_low, "zone_high": zone_high,
        }
    return signals


def _simulate_trade(bars, entry_i, side, entry, stop, risk, horizon=HORIZON, cost_r=DEFAULT_COST_R):
    if risk <= 0:
        raise ValueError("risk must be positive")
    tp1 = entry + TP1_R * risk if side == "BUY" else entry - TP1_R * risk
    tp2 = entry + TP2_R * risk if side == "BUY" else entry - TP2_R * risk
    hit1 = False
    last = min(len(bars) - 1, entry_i + horizon)
    for j in range(entry_i, last + 1):
        b = bars[j]
        active_stop = entry if hit1 else stop
        stop_hit = b["low"] <= active_stop if side == "BUY" else b["high"] >= active_stop
        tp1_hit = b["high"] >= tp1 if side == "BUY" else b["low"] <= tp1
        tp2_hit = b["high"] >= tp2 if side == "BUY" else b["low"] <= tp2
        # Conservative OHLC ordering: stop first when stop and target share a bar.
        if stop_hit:
            gross = 0.5 * TP1_R if hit1 else -1.0
            return {"net_r": gross - cost_r, "tp1_hit": hit1,
                    "outcome": "BE" if hit1 else "SL", "exit_index": j}
        if tp2_hit:
            return {"net_r": 0.5 * TP1_R + 0.5 * TP2_R - cost_r,
                    "tp1_hit": True, "outcome": "TP2", "exit_index": j}
        if tp1_hit:
            hit1 = True
    direction = 1.0 if side == "BUY" else -1.0
    remaining_r = (bars[last]["close"] - entry) * direction / risk
    gross = 0.5 * TP1_R + 0.5 * remaining_r if hit1 else remaining_r
    return {"net_r": gross - cost_r, "tp1_hit": hit1,
            "outcome": "TIME", "exit_index": last}


def _stats(trades):
    values = [x["net_r"] for x in trades]
    gains = sum(x for x in values if x > 0)
    losses = -sum(x for x in values if x < 0)
    equity = peak = drawdown = 0.0
    for value in values:
        equity += value
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    return {
        "trades": len(trades),
        "tp1_success": sum(bool(x["tp1_hit"]) for x in trades),
        "loss_before_tp1": sum(x["outcome"] == "SL" for x in trades),
        "net_r": sum(values),
        "avg_r": sum(values) / len(values) if values else 0.0,
        "profit_factor": gains / losses if losses else (None if gains == 0 else float("inf")),
        "max_drawdown_r": drawdown,
        "buy": sum(x["side"] == "BUY" for x in trades),
        "sell": sum(x["side"] == "SELL" for x in trades),
    }


def _run_segment(bars, signals, start, end, cost_r):
    rows = []
    # Keep a full 48-bar outcome inside each segment; no boundary leakage.
    last_signal = end - HORIZON - 2
    i = max(start, MIN_BARS)
    while i <= last_signal:
        sig = signals[i]
        if not sig:
            i += 1
            continue
        entry_i = i + 1
        trade = _simulate_trade(bars, entry_i, sig["side"], bars[entry_i]["open"],
                                sig["stop"], sig["risk"], cost_r=cost_r)
        trade["side"] = sig["side"]
        rows.append(trade)
        i = trade["exit_index"] + 1
    return _stats(rows)


def run_fib_supply_demand_backtest(bars, cost_r=DEFAULT_COST_R):
    """Fixed-rule chronological 70/30 backtest; no parameter search or live changes."""
    if len(bars) < MIN_BARS + HORIZON + 10:
        raise ValueError(f"نحتاج {MIN_BARS + HORIZON + 10} شمعة M30 مغلقة على الأقل")
    ordered = sorted(bars, key=lambda x: x["timestamp"])
    signals = _build_signals(ordered)
    split = int(len(ordered) * 0.70)
    warm_start = max(0, split - MIN_BARS - 50)
    oos_bars = ordered[warm_start:]
    oos_signals = _build_signals(oos_bars)
    oos_start = split - warm_start
    return {
        "strategy": "Fibonacci + Supply/Demand + Anchored VWAP",
        "bars": len(ordered),
        "start": datetime.fromtimestamp(ordered[0]["timestamp"], timezone.utc).strftime("%Y-%m-%d"),
        "end": datetime.fromtimestamp(ordered[-1]["timestamp"], timezone.utc).strftime("%Y-%m-%d"),
        "split_date": datetime.fromtimestamp(ordered[split]["timestamp"], timezone.utc).strftime("%Y-%m-%d"),
        "cost_r": cost_r,
        "full": _run_segment(ordered, signals, MIN_BARS, len(ordered), cost_r),
        "train": _run_segment(ordered, signals, MIN_BARS, split - HORIZON, cost_r),
        "out_of_sample": _run_segment(oos_bars, oos_signals, oos_start, len(oos_bars), cost_r),
    }
