"""Independent GTC-style market-structure school for XAUUSD.

This is an original approximation based on visible chart concepts (BOS/CHoCH,
liquidity sweeps, FVG and order blocks), not a reproduction of the proprietary
TradingView script. Confidence is a rule-evidence score, not win probability.
"""
from __future__ import annotations

import math
from typing import Any


SCHOOL_NAME = "GTC STRUCTURE"
SCHOOL_MARK = "◈"
SCHOOL_COLOR = "violet"


def _pivot_indices(bars, left=2, right=2):
    highs, lows = [], []
    for i in range(left, len(bars) - right):
        w = bars[i-left:i+right+1]
        if bars[i]["high"] >= max(x["high"] for x in w):
            highs.append(i)
        if bars[i]["low"] <= min(x["low"] for x in w):
            lows.append(i)
    return highs, lows


def analyze_gtc_structure(market_data: dict[str, Any], checked_at: float | None = None):
    """Return one independent signal candidate or None; uses closed M5/M15 bars."""
    m5 = list(market_data.get("m5") or [])
    m15 = list(market_data.get("m15") or [])
    if len(m5) < 40 or len(m15) < 30:
        return None

    # Market data fetcher supplies a forming final bar; exclude it consistently.
    m5 = m5[:-1]
    m15 = m15[:-1]
    if len(m5) < 30 or len(m15) < 25:
        return None

    last, prev = m5[-1], m5[-2]
    highs, lows = _pivot_indices(m15[-80:])
    if len(highs) < 2 or len(lows) < 2:
        return None

    # Confirmed M15 swing levels and recent M5 liquidity pools.
    h15 = [float(m15[-80:][i]["high"]) for i in highs]
    l15 = [float(m15[-80:][i]["low"]) for i in lows]
    swing_high, prior_high = h15[-1], h15[-2]
    swing_low, prior_low = l15[-1], l15[-2]

    close = float(last["close"])
    op = float(last["open"])
    high = float(last["high"])
    low = float(last["low"])
    prev_high = float(prev["high"])
    prev_low = float(prev["low"])

    buy_sweep = low < prev_low and close > prev_low and close > op
    sell_sweep = high > prev_high and close < prev_high and close < op
    buy_bos = close > swing_high
    sell_bos = close < swing_low

    # Three-candle fair-value gap, using closed candles only.
    a, c = m5[-3], m5[-1]
    buy_fvg = float(c["low"]) > float(a["high"])
    sell_fvg = float(c["high"]) < float(a["low"])

    # Simple displacement test relative to recent average candle range.
    ranges = [float(x["high"]) - float(x["low"]) for x in m5[-21:-1]]
    avg_range = sum(ranges) / max(1, len(ranges))
    displacement = abs(close - op) >= max(avg_range * 1.15, 0.01)

    # Directional structure from the latest two confirmed swing pairs.
    bullish_structure = swing_high > prior_high and swing_low > prior_low
    bearish_structure = swing_high < prior_high and swing_low < prior_low

    buy_evidence = {
        "BOS": buy_bos,
        "Liquidity sweep": buy_sweep,
        "FVG": buy_fvg,
        "Displacement": displacement and close > op,
        "Bullish structure": bullish_structure,
    }
    sell_evidence = {
        "BOS": sell_bos,
        "Liquidity sweep": sell_sweep,
        "FVG": sell_fvg,
        "Displacement": displacement and close < op,
        "Bearish structure": bearish_structure,
    }

    buy_score = sum(bool(v) for v in buy_evidence.values())
    sell_score = sum(bool(v) for v in sell_evidence.values())
    if buy_score >= 3 and buy_score > sell_score:
        side, evidence = "BUY", buy_evidence
        stop = min(float(last["low"]), float(prev["low"]), swing_low)
        if stop >= close:
            return None
    elif sell_score >= 3 and sell_score > buy_score:
        side, evidence = "SELL", sell_evidence
        stop = max(float(last["high"]), float(prev["high"]), swing_high)
        if stop <= close:
            return None
    else:
        return None

    risk = abs(close - stop)
    if not math.isfinite(risk) or risk <= 0:
        return None
    # Structural stop must remain reasonably close; avoid oversized setups.
    if risk > max(avg_range * 5.0, close * 0.004):
        return None

    sign = 1 if side == "BUY" else -1
    confidence = min(95, 55 + buy_score * 8 if side == "BUY" else 55 + sell_score * 8)
    reasons = [name for name, active in evidence.items() if active]
    return {
        "school": SCHOOL_NAME,
        "mark": SCHOOL_MARK,
        "color": SCHOOL_COLOR,
        "side": side,
        "entry": round(close, 3),
        "stop_loss": round(stop, 3),
        "tp1": round(close + sign * risk, 3),
        "tp2": round(close + sign * risk * 2, 3),
        "tp3": round(close + sign * risk * 3, 3),
        "confidence": int(confidence),
        "timeframe": "M5 / M15",
        "reason": " + ".join(reasons),
        "evidence": evidence,
    }


def format_gtc_signal(signal: dict[str, Any]) -> str:
    return (
        "◈ GTC STRUCTURE — YASS PRIME AI\n"
        f"إشارة {signal['side']} — XAU/USD\n"
        f"الثقة الفنية: {signal['confidence']}% (درجة أدلة وليست احتمال ربح)\n"
        f"الإطار: {signal['timeframe']}\n"
        f"Entry: {signal['entry']}\n"
        f"SL: {signal['stop_loss']}\n"
        f"TP1: {signal['tp1']}\n"
        f"TP2: {signal['tp2']}\n"
        f"TP3: {signal['tp3']}\n"
        f"سبب الدخول: {signal['reason']}\n"
        "مدرسة مستقلة؛ لا تدخل في تصويت PRIME SIGNAL (4/6).\n"
        "تنبيه: إشارة تحليلية وليست ضماناً للربح."
    )
