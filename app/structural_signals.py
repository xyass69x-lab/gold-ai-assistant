"""Structural Breakout Retest signal detection for XAU/USD M30."""
from collections import defaultdict
from datetime import datetime, timezone
from app.quant_engine import ema, atr

MIN_BARS = 220


def signals(bars):
    """Return signals only for the adopted Structural Breakout Retest setup."""
    n = len(bars)
    closes = [b["close"] for b in bars]
    e20, e50 = ema(closes, 20), ema(closes, 50)
    av = atr(bars)
    out = [None] * n
    for i in range(max(MIN_BARS, 50), n - 1):
        b, p = bars[i], bars[i - 1]
        if av[i] is None or av[i] <= 0 or e20[i] is None or e50[i] is None:
            continue
        if i < 22:
            continue
        level_hi = max(x["high"] for x in bars[i - 21:i - 1])
        level_lo = min(x["low"] for x in bars[i - 21:i - 1])
        broke_up = p["close"] > level_hi
        broke_dn = p["close"] < level_lo
        side = None
        risk = None
        if broke_up and b["low"] <= level_hi + .20 * av[i] and b["close"] > level_hi and b["close"] > b["open"]:
            side = "BUY"
            risk = max(1.2 * av[i], b["close"] - min(level_hi, b["low"]) + .10 * av[i])
        elif broke_dn and b["high"] >= level_lo - .20 * av[i] and b["close"] < level_lo and b["close"] < b["open"]:
            side = "SELL"
            risk = max(1.2 * av[i], max(level_lo, b["high"]) - b["close"] + .10 * av[i])
        if side and risk and risk <= 3.0 * av[i]:
            out[i] = {"side": side, "risk": risk, "price": b["close"], "atr": av[i]}
    return out
