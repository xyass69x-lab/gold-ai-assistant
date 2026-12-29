"""Six-school XAUUSD confluence and structural levels; closed candles only."""
import math
import os

from app.strategy_mtf import ema, atr


SCHOOLS = ("SMC", "AMD", "ICT", "TREND", "MOMENTUM", "MEAN_REVERSION")


def _pivots(bars, left=2, right=2):
    highs, lows = [], []
    for i in range(left, len(bars) - right):
        window = bars[i-left:i+right+1]
        bar = bars[i]
        if bar["high"] >= max(x["high"] for x in window):
            highs.append(float(bar["high"]))
        if bar["low"] <= min(x["low"] for x in window):
            lows.append(float(bar["low"]))
    return highs, lows


def _unique_levels(values, minimum_gap):
    result = []
    for value in sorted((float(x) for x in values if math.isfinite(float(x)))):
        if not result or abs(value - result[-1]) >= minimum_gap:
            result.append(value)
    return result


def analyze_confluence(data, side, entry, pip_size=None, require_confluence=True):
    """Return six independent directional votes, structural targets and stop.

    Inputs are closed M5/M15/H1 bars. The score is a technical evidence count,
    not a win probability. No future candles are accessed.
    """
    from datetime import datetime
    checked_at = data.get("checked_at")
    try:
        now_ts = datetime.fromisoformat(str(checked_at).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return {"ok": False, "reason": "missing_checked_at"}
    m5 = [b for b in data.get("m5", [])
          if int(b["timestamp"]) + 300 <= now_ts]
    m15 = [b for b in data.get("m15", [])
           if int(b["timestamp"]) + 900 <= now_ts]
    h1 = [b for b in data.get("h1", [])
          if int(b["timestamp"]) + 3600 <= now_ts]
    if len(m5) < 60 or len(m15) < 205 or len(h1) < 30:
        return {"ok": False, "reason": "insufficient_closed_history"}

    side = str(side).upper()
    if side not in ("BUY", "SELL") or not math.isfinite(float(entry)) or float(entry) <= 0:
        return {"ok": False, "reason": "invalid_candidate"}
    direction = 1 if side == "BUY" else -1
    expected = "BULLISH" if side == "BUY" else "BEARISH"
    votes = {}

    # 1) SMC: confirmed swing structure, break of structure, or liquidity sweep.
    highs, lows = _pivots(m15[-80:])
    last = m15[-1]
    prev = m15[-2]
    # M15 is the primary confirmation candle: it must close in the candidate direction.
    if (side == "BUY" and last["close"] <= last["open"]) or (side == "SELL" and last["close"] >= last["open"]):
        return {"ok": False, "reason": "m15_confirmation_candle_failed"}
    bullish_structure = len(highs) >= 2 and len(lows) >= 2 and highs[-1] >= highs[-2] and lows[-1] >= lows[-2]
    bearish_structure = len(highs) >= 2 and len(lows) >= 2 and highs[-1] <= highs[-2] and lows[-1] <= lows[-2]
    buy_sweep = last["low"] < prev["low"] and last["close"] > prev["low"]
    sell_sweep = last["high"] > prev["high"] and last["close"] < prev["high"]
    smc_buy = bullish_structure or (buy_sweep and last["close"] > last["open"])
    smc_sell = bearish_structure or (sell_sweep and last["close"] < last["open"])
    votes["SMC"] = "BUY" if smc_buy else "SELL" if smc_sell else None

    # 2) AMD: range accumulation -> sweep/manipulation -> directional close.
    range_bars = m15[-21:-1]
    range_high = max(x["high"] for x in range_bars)
    range_low = min(x["low"] for x in range_bars)
    range_size = max(range_high - range_low, 1e-9)
    body = abs(last["close"] - last["open"])
    buy_manipulation = last["low"] < range_low and last["close"] > range_low and last["close"] > last["open"]
    sell_manipulation = last["high"] > range_high and last["close"] < range_high and last["close"] < last["open"]
    buy_distribution = last["close"] > range_high and last["close"] > last["open"] and body >= range_size * 0.08
    sell_distribution = last["close"] < range_low and last["close"] < last["open"] and body >= range_size * 0.08
    votes["AMD"] = "BUY" if (buy_manipulation or buy_distribution) else "SELL" if (sell_manipulation or sell_distribution) else None

    # 3) ICT: displacement/FVG plus liquidity sweep or premium/discount location.
    third = m15[-3]
    buy_fvg = last["low"] > third["high"]
    sell_fvg = last["high"] < third["low"]
    midpoint = (range_high + range_low) / 2
    buy_ict = (buy_sweep or buy_fvg) and last["close"] <= midpoint + 0.25 * range_size
    sell_ict = (sell_sweep or sell_fvg) and last["close"] >= midpoint - 0.25 * range_size
    votes["ICT"] = "BUY" if buy_ict else "SELL" if sell_ict else None

    # 4) Trend following: EMA20/50/200 alignment on M15, with H1 direction.
    closes15 = [float(x["close"]) for x in m15]
    e20, e50, e200 = ema(closes15, 20), ema(closes15, 50), ema(closes15, 200)
    i = len(closes15) - 1
    trend = None
    if e20[i] is not None and e50[i] is not None and e200[i] is not None:
        if closes15[i] > e20[i] > e50[i] > e200[i] and e200[i] > e200[i-5]:
            trend = "BUY"
        elif closes15[i] < e20[i] < e50[i] < e200[i] and e200[i] < e200[i-5]:
            trend = "SELL"
    votes["TREND"] = trend

    # 5) Momentum: RSI and 3-bar close-to-close impulse on M5.
    closes5 = [float(x["close"]) for x in m5]
    from app.strategy_mtf import rsi
    rsi_values = rsi(closes5, 14)
    j = len(closes5) - 1
    impulse = closes5[j] - closes5[j-3]
    momentum = None
    if rsi_values[j] is not None:
        if rsi_values[j] >= 54 and impulse > 0:
            momentum = "BUY"
        elif rsi_values[j] <= 46 and impulse < 0:
            momentum = "SELL"
    votes["MOMENTUM"] = momentum

    # 6) Mean reversion: only a stretched M5 move with a reversal close.
    window = closes5[-20:]
    mean = sum(window) / len(window)
    variance = sum((x-mean)**2 for x in window) / len(window)
    std = math.sqrt(variance)
    mr = None
    if std > 0:
        z = (closes5[-1] - mean) / std
        last5 = m5[-1]
        if z <= -1.6 and last5["close"] > last5["open"]:
            mr = "BUY"
        elif z >= 1.6 and last5["close"] < last5["open"]:
            mr = "SELL"
    votes["MEAN_REVERSION"] = mr

    aligned = [name for name, vote in votes.items() if vote == side]
    opposed = [name for name, vote in votes.items() if vote and vote != side]
    score = len(aligned)
    if not require_confluence:
        return {"ok": True, "score": score, "votes": votes, "aligned": aligned, "opposed": opposed}
    # Require four of six directional votes, with no more than one opposing vote.
    if score < 4 or len(opposed) > 1:
        return {
            "ok": False, "reason": "insufficient_school_confluence",
            "score": score, "votes": votes, "aligned": aligned, "opposed": opposed,
        }

    # Structural levels from confirmed M15 and H1 swing points.
    h1_highs, h1_lows = _pivots(h1[-120:])
    all_highs = highs + h1_highs
    all_lows = lows + h1_lows
    m15_atr = atr(m15, 14)[-1]
    if not m15_atr or m15_atr <= 0:
        return {"ok": False, "reason": "invalid_atr", "score": score, "votes": votes}

    pip = float(pip_size if pip_size is not None else os.getenv("GOLD_PIP_SIZE", "0.01"))
    if not math.isfinite(pip) or pip <= 0:
        return {"ok": False, "reason": "invalid_gold_pip_size"}
    minimum_stop = 80.0 * pip

    price = float(entry)
    if side == "BUY":
        resistances = _unique_levels([x for x in all_highs if x > price], max(pip, 0.12*m15_atr))
        supports = [x for x in all_lows if x < price]
        structural_stop = max(supports) if supports else price - 1.5*m15_atr
        stop = min(structural_stop, price - max(minimum_stop, 1.5*m15_atr))
        targets = list(resistances)
        fallback = [price + 1.5*m15_atr, price + 2.5*m15_atr, price + 3.5*m15_atr]
    else:
        supports = _unique_levels([x for x in all_lows if x < price], max(pip, 0.12*m15_atr))
        resistances = [x for x in all_highs if x > price]
        structural_stop = min(resistances) if resistances else price + 1.5*m15_atr
        stop = max(structural_stop, price + max(minimum_stop, 1.5*m15_atr))
        targets = list(reversed(supports))
        fallback = [price - 1.5*m15_atr, price - 2.5*m15_atr, price - 3.5*m15_atr]

    # TP1 must always be a real nearby support/resistance swing level.
    # ATR extensions may fill TP2/TP3 only when further structural levels are absent.
    targets = [x for x in targets if (x > price if side == "BUY" else 0 < x < price)]
    targets = sorted(targets, reverse=(side == "SELL"))
    if not targets:
        return {"ok": False, "reason": "no_structural_tp1_level", "score": score, "votes": votes}
    gap = max(0.35*m15_atr, 10*pip)
    chosen = [targets[0]]
    for level in targets[1:]:
        if len(chosen) == 3:
            break
        if abs(level - chosen[-1]) >= gap:
            chosen.append(level)
    structural_count = len(chosen)
    for level in fallback:
        if len(chosen) == 3:
            break
        farther = level > chosen[-1] if side == "BUY" else 0 < level < chosen[-1]
        if farther and abs(level - chosen[-1]) >= gap:
            chosen.append(level)
    if len(chosen) < 3:
        return {"ok": False, "reason": "insufficient_structural_targets", "score": score, "votes": votes}
    target_source = "structure_only" if structural_count == 3 else "tp1_structure_tp2_tp3_mixed"

    risk = abs(price - stop)
    if risk < minimum_stop:
        return {"ok": False, "reason": "stop_below_80_pips", "score": score, "votes": votes}
    if abs(chosen[2] - price) < 2.0*risk:
        return {"ok": False, "reason": "tp3_below_minimum_2R", "score": score, "votes": votes}

    return {
        "ok": True, "score": score, "votes": votes, "aligned": aligned,
        "opposed": opposed, "stop_loss": round(stop, 4),
        "tp1": round(chosen[0], 4), "tp2": round(chosen[1], 4),
        "tp3": round(chosen[2], 4), "target_source": target_source,
        "pip_size": pip, "minimum_stop_distance": round(minimum_stop, 4),
        "atr_m15": round(m15_atr, 4),
    }
