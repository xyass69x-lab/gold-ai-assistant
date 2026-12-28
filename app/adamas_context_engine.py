"""Research-only, event-sequenced ADAMAS context engine.

This module deliberately does not replace or import into the live MATH FLOW
engine. It models observable OHLC proxies, not actual institutional orders.
All event decisions are made using bars available at the evaluation timestamp.
"""
from __future__ import annotations

from datetime import datetime, timezone
from statistics import mean


def _atr(bars, period=14):
    if len(bars) < period + 1:
        return None
    values = []
    for i, bar in enumerate(bars):
        prev = bars[i - 1]["close"] if i else bar["close"]
        values.append(max(
            bar["high"] - bar["low"],
            abs(bar["high"] - prev),
            abs(bar["low"] - prev),
        ))
    return mean(values[-period:])


def _confirmed_pivots(bars, left=2, right=2):
    """Return pivots only at the bar where their right-side confirmation exists."""
    highs, lows = [], []
    for confirm_at in range(left + right, len(bars)):
        pivot_at = confirm_at - right
        window = bars[pivot_at-left:pivot_at+right+1]
        pivot = bars[pivot_at]
        if all(pivot["high"] >= x["high"] for j, x in enumerate(window)
               if j != left):
            highs.append({"index": pivot_at, "confirmed_at": confirm_at,
                          "price": pivot["high"]})
        if all(pivot["low"] <= x["low"] for j, x in enumerate(window)
               if j != left):
            lows.append({"index": pivot_at, "confirmed_at": confirm_at,
                         "price": pivot["low"]})
    return highs, lows


def _candle_strength(bar, direction):
    span = max(bar["high"] - bar["low"], 1e-12)
    body = abs(bar["close"] - bar["open"])
    close_pos = (bar["close"] - bar["low"]) / span
    if direction == "BUY":
        return body / span >= 0.55 and close_pos >= 0.70 and bar["close"] > bar["open"]
    return body / span >= 0.55 and close_pos <= 0.30 and bar["close"] < bar["open"]


def _find_zone(bars, bos_index, direction, atr):
    """Find the nearest opposing candle OB proxy and a recent three-candle FVG."""
    ob = None
    start = max(1, bos_index - 8)
    for j in range(bos_index - 1, start - 1, -1):
        x = bars[j]
        opposing = x["close"] < x["open"] if direction == "BUY" else x["close"] > x["open"]
        if opposing:
            ob = (x["low"], x["high"])
            break

    fvg = None
    for j in range(max(2, bos_index - 4), bos_index + 1):
        if direction == "BUY" and bars[j]["low"] > bars[j-2]["high"]:
            fvg = (bars[j-2]["high"], bars[j]["low"])
        elif direction == "SELL" and bars[j]["high"] < bars[j-2]["low"]:
            fvg = (bars[j]["high"], bars[j-2]["low"])
    return ob, fvg


def analyze_adamas_context(bars, max_event_age=24):
    """Analyze market context as a sequence: liquidity -> displacement/BOS ->
    return to a valid zone -> rejection/trigger. Returns a diagnostic state
    even when no trade is ready.
    """
    if len(bars) < 80:
        return {"side": None, "phase": "INSUFFICIENT_HISTORY",
                "reason": "يلزم 80 شمعة M30 على الأقل"}

    current = bars[-1]
    atr = _atr(bars)
    if not atr or atr <= 0:
        return {"side": None, "phase": "INVALID_VOLATILITY"}

    highs, lows = _confirmed_pivots(bars)
    if len(highs) < 2 or len(lows) < 2:
        return {"side": None, "phase": "STRUCTURE_FORMING"}

    last_highs, last_lows = highs[-2:], lows[-2:]
    bullish_structure = (last_highs[-1]["price"] > last_highs[-2]["price"]
                         and last_lows[-1]["price"] > last_lows[-2]["price"])
    bearish_structure = (last_highs[-1]["price"] < last_highs[-2]["price"]
                         and last_lows[-1]["price"] < last_lows[-2]["price"])
    if bullish_structure and not bearish_structure:
        bias = "BUY"
    elif bearish_structure and not bullish_structure:
        bias = "SELL"
    else:
        bias = "NEUTRAL"

    # Detect the latest confirmed liquidity raid using only preceding bars.
    sweep = None
    scan_start = max(20, len(bars) - max_event_age - 20)
    for i in range(scan_start, len(bars)):
        prior = bars[max(0, i-20):i]
        if len(prior) < 10:
            continue
        prior_high = max(x["high"] for x in prior)
        prior_low = min(x["low"] for x in prior)
        x = bars[i]
        if x["low"] < prior_low and x["close"] > prior_low:
            sweep = {"direction": "BUY", "index": i, "level": prior_low, "extreme": x["low"]}
        if x["high"] > prior_high and x["close"] < prior_high:
            sweep = {"direction": "SELL", "index": i, "level": prior_high, "extreme": x["high"]}

    diagnostics = {
        "bias": bias,
        "bullish_structure": bullish_structure,
        "bearish_structure": bearish_structure,
        "liquidity_sweep": sweep,
        "atr": round(atr, 4),
        "score_note": "مؤشر أدلة سياقية وليس احتمال ربح أو قياس تدفق مؤسسي",
    }
    if not sweep:
        return {"side": None, "phase": "WAIT_LIQUIDITY", "diagnostics": diagnostics}
    direction = sweep["direction"]
    age = len(bars) - 1 - sweep["index"]
    if age > max_event_age:
        return {"side": None, "phase": "SWEEP_EXPIRED", "diagnostics": diagnostics}
    if bias not in (direction, "NEUTRAL"):
        return {"side": None, "phase": "CONFLICTING_STRUCTURE",
                "diagnostics": diagnostics}

    # Require a displacement/BOS after the sweep; a BOS from before the raid
    # cannot satisfy this stage.
    pivots = highs if direction == "BUY" else lows
    prior_levels = [p for p in pivots if p["confirmed_at"] <= sweep["index"]]
    if not prior_levels:
        return {"side": None, "phase": "WAIT_BOS", "diagnostics": diagnostics}
    bos_level = prior_levels[-1]["price"]
    bos_index = None
    for i in range(sweep["index"] + 1, len(bars)):
        x = bars[i]
        broke = x["close"] > bos_level if direction == "BUY" else x["close"] < bos_level
        if broke and _candle_strength(x, direction) and (x["high"] - x["low"]) >= 0.8 * atr:
            bos_index = i
            break
    if bos_index is None:
        diagnostics["bos_level"] = bos_level
        return {"side": None, "phase": "WAIT_DISPLACEMENT_BOS",
                "diagnostics": diagnostics}

    if len(bars) - 1 - bos_index > max_event_age:
        return {"side": None, "phase": "BOS_RETEST_EXPIRED",
                "diagnostics": diagnostics}

    ob, fvg = _find_zone(bars, bos_index, direction, atr)
    bos_bar = bars[bos_index]
    if direction == "BUY":
        impulse = bos_bar["high"] - sweep["extreme"]
        fib_zone = (bos_bar["high"] - 0.79*impulse,
                    bos_bar["high"] - 0.50*impulse) if impulse > 0 else None
    else:
        impulse = sweep["extreme"] - bos_bar["low"]
        fib_zone = (bos_bar["low"] + 0.50*impulse,
                    bos_bar["low"] + 0.79*impulse) if impulse > 0 else None
    zones = [z for z in (ob, fvg, fib_zone) if z]
    if not zones:
        return {"side": None, "phase": "WAIT_VALID_ZONE",
                "diagnostics": {**diagnostics, "bos_level": bos_level}}

    # A retracement must happen after BOS. Fib is measured from the sweep
    # extreme to the displacement extreme; it is context, not a mandatory gate.
    post_bos = bars[bos_index + 1:]
    if not post_bos:
        return {"side": None, "phase": "WAIT_RETRACE",
                "diagnostics": {**diagnostics, "order_block": ob, "fvg": fvg}}
    touched_zone = any(
        x["low"] <= z[1] + 0.10*atr and x["high"] >= z[0] - 0.10*atr
        for x in post_bos for z in zones
    )
    if not touched_zone:
        return {"side": None, "phase": "WAIT_RETRACE",
                "diagnostics": {**diagnostics, "order_block": ob, "fvg": fvg}}

    # Trigger is a fresh close in the intended direction after mitigation.
    last = bars[-1]
    trigger = _candle_strength(last, direction)
    if not trigger:
        return {"side": None, "phase": "WAIT_TRIGGER",
                "diagnostics": {**diagnostics, "order_block": ob, "fvg": fvg,
                                "bos_index": bos_index, "zone_mitigated": True}}

    # Evidence score is descriptive. The sequence itself, not a 5/6 checklist,
    # governs readiness.
    evidence = {
        "structure_alignment": bias == direction,
        "liquidity_raid": True,
        "displacement_bos": True,
        "order_block_available": ob is not None,
        "fvg_available": fvg is not None,
        "fib_zone_available": fib_zone is not None,
        "zone_mitigated": touched_zone,
        "trigger_candle": trigger,
    }
    score = round(100 * sum(evidence.values()) / len(evidence))
    entry = last["close"]
    risk = 1.2 * atr
    stop = entry - risk if direction == "BUY" else entry + risk
    tp1 = entry + 2*risk if direction == "BUY" else entry - 2*risk
    tp2 = entry + 2.5*risk if direction == "BUY" else entry - 2.5*risk
    diagnostics.update({
        "bos_level": bos_level, "bos_index": bos_index,
        "order_block": ob, "fvg": fvg, "fib_retracement_zone": fib_zone, "zone_mitigated": touched_zone,
        "evidence": evidence, "score": score,
        "score_note": "درجة اكتمال الأدلة وليست نسبة نجاح",
    })
    return {
        "side": direction, "phase": "READY", "entry": entry, "stop": stop,
        "tp1": tp1, "tp2": tp2, "score": score,
        "candle_at": datetime.fromtimestamp(current["timestamp"], timezone.utc).isoformat(),
        "diagnostics": diagnostics,
    }



def run_adamas_context_backtest(bars, cost_r=0.05, max_hold=24):
    """Chronological 70/30 OOS test for the research engine.

    Signals are evaluated on a closed bar and entered at the next bar open.
    Intrabar ambiguity is resolved conservatively: SL is checked before targets.
    """
    if len(bars) < 500:
        raise ValueError("تحتاج العينة إلى 500 شمعة M30 على الأقل")
    split = int(len(bars) * 0.70)
    phases = {}
    trades = []
    i = max(80, split)
    while i < len(bars) - 1:
        result = analyze_adamas_context(bars[:i+1])
        phase = result.get("phase", "UNKNOWN")
        phases[phase] = phases.get(phase, 0) + 1
        if result.get("side") not in ("BUY", "SELL"):
            i += 1
            continue

        side = result["side"]
        entry_i = i + 1
        entry = bars[entry_i]["open"]
        atr = result["diagnostics"]["atr"]
        risk = 1.2 * atr
        stop = entry - risk if side == "BUY" else entry + risk
        tp1 = entry + 2.0*risk if side == "BUY" else entry - 2.0*risk
        tp2 = entry + 2.5*risk if side == "BUY" else entry - 2.5*risk
        hit1 = False
        exit_i = min(len(bars)-1, entry_i + max_hold)
        net = None
        outcome = "TIME"
        for j in range(entry_i, exit_i + 1):
            bar = bars[j]
            sl = bar["low"] <= (entry if hit1 else stop) if side == "BUY" else bar["high"] >= (entry if hit1 else stop)
            one = bar["high"] >= tp1 if side == "BUY" else bar["low"] <= tp1
            two = bar["high"] >= tp2 if side == "BUY" else bar["low"] <= tp2
            if sl:
                net = (1.0 - cost_r) if hit1 else (-1.0 - cost_r)
                outcome, exit_i = ("BE" if hit1 else "SL"), j
                break
            if two:
                hit1, net, outcome, exit_i = True, 2.25 - cost_r, "TP2", j
                break
            if one:
                hit1 = True
        if net is None:
            move_r = ((bars[exit_i]["close"] - entry) / risk if side == "BUY"
                      else (entry - bars[exit_i]["close"]) / risk)
            net = (1.0 + 0.5*move_r if hit1 else move_r) - cost_r
        trades.append({
            "side": side, "entry_time": bars[entry_i]["timestamp"],
            "exit_time": bars[exit_i]["timestamp"], "entry": entry,
            "stop": stop, "tp1": tp1, "tp2": tp2, "tp1_hit": hit1,
            "outcome": outcome, "net_r": net,
            "phase": phase, "evidence_score": result["score"],
        })
        i = exit_i + 1

    gross_win = sum(t["net_r"] for t in trades if t["net_r"] > 0)
    gross_loss = abs(sum(t["net_r"] for t in trades if t["net_r"] < 0))
    equity = peak = drawdown = 0.0
    for trade in trades:
        equity += trade["net_r"]
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    return {
        "bars": len(bars), "split_index": split,
        "oos_candles_evaluated": sum(phases.values()),
        "phase_counts": phases, "trades": trades,
        "oos_trades": len(trades),
        "tp1_success": sum(t["tp1_hit"] for t in trades),
        "losses_before_tp1": sum(t["outcome"] == "SL" for t in trades),
        "buy": sum(t["side"] == "BUY" for t in trades),
        "sell": sum(t["side"] == "SELL" for t in trades),
        "net_r": sum(t["net_r"] for t in trades),
        "profit_factor": gross_win / gross_loss if gross_loss else (None if not gross_win else 99.0),
        "max_drawdown_r": drawdown,
        "method": "70/30 chronological OOS; closed-bar sequence; next-bar-open; SL-first; TP1 2R 50%; TP2 2.5R; cost 0.05R",
    }
