"""GTC Structure v2: M15/H1 context with confirmed M5 execution.

All decisions use closed candles. Backtests enter at the next M5 open.
Gold point convention follows the project's established fixed-point tests:
1 point = 0.10 XAU/USD price units.
"""
from __future__ import annotations

import math
from typing import Any

SCHOOL_NAME = "GTC STRUCTURE"
SCHOOL_MARK = "◈"
SCHOOL_COLOR = "violet"

POINT_SIZE = 0.10
STOP_POINTS = 90
TP1_POINTS = 100
TP2_POINTS = 150
PARTIAL_FRACTION = 0.50
MAX_HOLD_M5 = 24


def _ema(values, period):
    if not values:
        return []
    alpha = 2.0 / (period + 1.0)
    out = [None] * len(values)
    if len(values) < period:
        return out
    seed = sum(values[:period]) / period
    out[period - 1] = seed
    for i in range(period, len(values)):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def _pivot_indices(bars, left=2, right=2):
    highs, lows = [], []
    for i in range(left, len(bars) - right):
        window = bars[i-left:i+right+1]
        if bars[i]["high"] >= max(x["high"] for x in window):
            highs.append(i)
        if bars[i]["low"] <= min(x["low"] for x in window):
            lows.append(i)
    return highs, lows


def _valid_bar(bar):
    try:
        values = [float(bar[k]) for k in ("open", "high", "low", "close")]
        return all(math.isfinite(v) and v > 0 for v in values) and (
            values[2] <= min(values[0], values[3]) <= max(values[0], values[3]) <= values[1]
        )
    except (KeyError, TypeError, ValueError):
        return False


def _latest_closed(bars, close_at):
    return [b for b in bars if float(b.get("timestamp", 0)) + close_at <= close_at] if False else bars


def _analyze_closed(m5, m15, h1):
    """Analyze only supplied closed bars and return a confirmed M5 signal or None."""
    if len(m5) < 30 or len(m15) < 25 or len(h1) < 55:
        return None
    if not all(_valid_bar(x) for x in (m5[-1], m15[-1], h1[-1])):
        return None

    # H1 directional regime: EMA20/EMA50 alignment and close on the same side.
    h1_closes = [float(x["close"]) for x in h1]
    e20, e50 = _ema(h1_closes, 20), _ema(h1_closes, 50)
    hi = len(h1) - 1
    h1_side = None
    if e20[hi] is not None and e50[hi] is not None:
        if h1_closes[hi] > e20[hi] > e50[hi] and e50[hi] > e50[hi-3]:
            h1_side = "BUY"
        elif h1_closes[hi] < e20[hi] < e50[hi] and e50[hi] < e50[hi-3]:
            h1_side = "SELL"
    if not h1_side:
        return None

    # M15 structure: two confirmed swing highs and lows must form HH/HL or LH/LL.
    structure_bars = m15[-100:]
    swing_highs, swing_lows = _pivot_indices(structure_bars, 2, 2)
    if len(swing_highs) < 2 or len(swing_lows) < 2:
        return None
    sh = [float(structure_bars[i]["high"]) for i in swing_highs[-2:]]
    sl = [float(structure_bars[i]["low"]) for i in swing_lows[-2:]]
    m15_side = None
    if sh[-1] > sh[-2] and sl[-1] > sl[-2]:
        m15_side = "BUY"
    elif sh[-1] < sh[-2] and sl[-1] < sl[-2]:
        m15_side = "SELL"
    if m15_side != h1_side:
        return None

    # M5 confirmation candle: sweep of 12-bar liquidity, close through a
    # 3-bar micro-structure level, and displacement relative to recent range.
    last = m5[-1]
    prior12 = m5[-13:-1]
    prior3 = m5[-4:-1]
    if len(prior12) < 12 or len(prior3) < 3:
        return None
    liquidity_low = min(float(x["low"]) for x in prior12)
    liquidity_high = max(float(x["high"]) for x in prior12)
    micro_high = max(float(x["high"]) for x in prior3)
    micro_low = min(float(x["low"]) for x in prior3)
    body = abs(float(last["close"]) - float(last["open"]))
    ranges = [float(x["high"]) - float(x["low"]) for x in m5[-21:-1]]
    avg_range = sum(ranges) / len(ranges) if ranges else 0.0
    if avg_range <= 0:
        return None

    if h1_side == "BUY":
        sweep = float(last["low"]) < liquidity_low and float(last["close"]) > liquidity_low
        bos = float(last["close"]) > micro_high
        directional_close = float(last["close"]) > float(last["open"])
        fvg = float(last["low"]) > float(m5[-3]["high"])
        close_location = (float(last["close"]) - float(last["low"])) / max(
            float(last["high"]) - float(last["low"]), 1e-9
        )
    else:
        sweep = float(last["high"]) > liquidity_high and float(last["close"]) < liquidity_high
        bos = float(last["close"]) < micro_low
        directional_close = float(last["close"]) < float(last["open"])
        fvg = float(last["high"]) < float(m5[-3]["low"])
        close_location = (float(last["high"]) - float(last["close"])) / max(
            float(last["high"]) - float(last["low"]), 1e-9
        )

    displacement = directional_close and body >= 1.20 * avg_range
    strong_close = close_location >= 0.75
    if not (sweep and bos and displacement):
        return None

    # Confidence is a post-close evidence score, not a statistical win chance.
    evidence = {
        "H1 trend": True,
        "M15 structure": True,
        "Liquidity sweep": bool(sweep),
        "M5 BOS": bool(bos),
        "Displacement": bool(displacement),
        "FVG": bool(fvg),
        "Strong close": bool(strong_close),
    }
    confidence = min(99, 55 + 6 * sum(bool(v) for v in evidence.values()))
    return {
        "school": SCHOOL_NAME,
        "mark": SCHOOL_MARK,
        "color": SCHOOL_COLOR,
        "side": h1_side,
        "confidence": int(confidence),
        "timeframe": "H1 bias / M15 structure / M5 confirmation",
        "confirmation_candle_at": float(last.get("timestamp", 0)),
        "reason": " + ".join(name for name, active in evidence.items() if active),
        "evidence": evidence,
        "point_size": POINT_SIZE,
        "stop_points": STOP_POINTS,
        "tp1_points": TP1_POINTS,
        "tp2_points": TP2_POINTS,
    }


def analyze_gtc_structure(market_data: dict[str, Any], checked_at: float | None = None):
    """Live adapter: discard forming bars, then analyze the latest confirmed candle."""
    m5 = list(market_data.get("m5") or [])
    m15 = list(market_data.get("m15") or [])
    h1 = list(market_data.get("h1") or [])
    if len(m5) < 31 or len(m15) < 26 or len(h1) < 56:
        return None

    # Market data fetcher provides a forming final M5 bar. Higher timeframe
    # arrays may also end in a forming candle; use checked_at to filter all.
    if checked_at is None:
        checked_at = market_data.get("checked_at")
    try:
        from datetime import datetime
        now_ts = (float(checked_at) if isinstance(checked_at, (int, float))
                  else datetime.fromisoformat(str(checked_at).replace("Z", "+00:00")).timestamp())
    except (TypeError, ValueError):
        return None
    m5 = [b for b in m5 if float(b.get("timestamp", 0)) + 300 <= now_ts]
    m15 = [b for b in m15 if float(b.get("timestamp", 0)) + 900 <= now_ts]
    h1 = [b for b in h1 if float(b.get("timestamp", 0)) + 3600 <= now_ts]
    signal = _analyze_closed(m5, m15, h1)
    if not signal:
        return None

    entry = float(m5[-1]["close"])
    sign = 1 if signal["side"] == "BUY" else -1
    signal.update({
        "entry": round(entry, 3),
        "stop_loss": round(entry - sign * STOP_POINTS * POINT_SIZE, 3),
        "tp1": round(entry + sign * TP1_POINTS * POINT_SIZE, 3),
        "tp2": round(entry + sign * TP2_POINTS * POINT_SIZE, 3),
    })
    return signal


def format_gtc_signal(signal: dict[str, Any]) -> str:
    return (
        "◈ GTC STRUCTURE V2 — YASS PRIME AI\n"
        f"إشارة {signal['side']} — XAU/USD\n"
        f"الثقة الفنية بعد إغلاق شمعة التأكيد: {signal['confidence']}% "
        "(درجة تحقق الشروط وليست احتمال ربح)\n"
        f"الإطار: {signal['timeframe']}\n"
        f"Entry: {signal['entry']}\n"
        f"SL: {signal['stop_loss']} (90 نقطة)\n"
        f"TP1: {signal['tp1']} (100 نقطة)\n"
        f"TP2: {signal['tp2']} (150 نقطة)\n"
        f"سبب الدخول: {signal['reason']}\n"
        "إشارة مستقلة — لا تدخل في تصويت PRIME SIGNAL."
    )
