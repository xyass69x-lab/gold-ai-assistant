"""Independent, closed-candle OHLC backtest for GTC Structure v2."""
from __future__ import annotations

from app.gtc_structure_v2 import (
    MAX_HOLD_M5, PARTIAL_FRACTION, POINT_SIZE, STOP_POINTS,
    TP1_POINTS, TP2_POINTS, _analyze_closed,
)

M5_SECONDS = 300
M15_SECONDS = 900
H1_SECONDS = 3600
MIN_M5_BARS = 500  # يسمح بعينة المصدر القديم القصيرة؛ النتائج استكشافية فقط


def _stats(trades):
    values = [float(t["net_points"]) for t in trades]
    gross_profit = sum(x for x in values if x > 0)
    gross_loss = abs(sum(x for x in values if x < 0))
    equity = peak = drawdown = 0.0
    for value in values:
        equity += value
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    tp1_count = sum(t["tp1_hit"] for t in trades)
    tp2_count = sum(t["exit"] == "TP2" for t in trades)
    stop_count = sum(t["exit"] == "SL" for t in trades)
    return {
        "trades": len(trades),
        "tp1_hit": tp1_count,
        "tp2_hit": tp2_count,
        "stop": stop_count,
        "time_exit": sum(t["exit"] == "TIME" for t in trades),
        "win_rate_tp1": round(100 * tp1_count / len(trades), 2) if trades else None,
        "net_points": round(sum(values), 2),
        "net_r": round(sum(values) / STOP_POINTS, 3),
        "profit_factor": round(gross_profit / gross_loss, 3) if gross_loss else (99.0 if gross_profit else None),
        "max_drawdown_points": round(drawdown, 2),
        "buy": sum(t["side"] == "BUY" for t in trades),
        "sell": sum(t["side"] == "SELL" for t in trades),
        "average_confidence": round(sum(t["confidence"] for t in trades) / len(trades), 2) if trades else None,
    }


def _simulate(m5, entry_index, side):
    entry = float(m5[entry_index]["open"])
    sign = 1 if side == "BUY" else -1
    stop = entry - sign * STOP_POINTS * POINT_SIZE
    tp1 = entry + sign * TP1_POINTS * POINT_SIZE
    tp2 = entry + sign * TP2_POINTS * POINT_SIZE
    tp1_hit = False
    last_index = min(len(m5) - 1, entry_index + MAX_HOLD_M5 - 1)

    for j in range(entry_index, last_index + 1):
        bar = m5[j]
        high, low = float(bar["high"]), float(bar["low"])
        stop_hit = low <= stop if side == "BUY" else high >= stop
        tp1_now = high >= tp1 if side == "BUY" else low <= tp1
        tp2_now = high >= tp2 if side == "BUY" else low <= tp2

        # Conservative OHLC rule: if stop and a target are touched in one
        # candle, count the stop first, even if TP1 had been reached earlier.
        if stop_hit:
            net = (-STOP_POINTS if not tp1_hit else
                   PARTIAL_FRACTION * TP1_POINTS - PARTIAL_FRACTION * STOP_POINTS)
            return net, j, "SL", tp1_hit
        if tp2_now:
            return (
                PARTIAL_FRACTION * TP1_POINTS + PARTIAL_FRACTION * TP2_POINTS,
                j, "TP2", True,
            )
        if tp1_now:
            tp1_hit = True

    last_close = float(m5[last_index]["close"])
    remaining_move = (last_close - entry) / POINT_SIZE if side == "BUY" else (entry - last_close) / POINT_SIZE
    net = (PARTIAL_FRACTION * TP1_POINTS + PARTIAL_FRACTION * remaining_move
           if tp1_hit else remaining_move)
    return net, last_index, "TIME", tp1_hit


def run_gtc_backtest(market_data, cost_points=0.0):
    """Run full/train/OOS tests. Entries occur at next M5 open after confirmation."""
    m5 = sorted(list(market_data.get("m5") or []), key=lambda x: x["timestamp"])
    m15 = sorted(list(market_data.get("m15") or []), key=lambda x: x["timestamp"])
    h1 = sorted(list(market_data.get("h1") or []), key=lambda x: x["timestamp"])
    if len(m5) < MIN_M5_BARS:
        raise ValueError(f"نحتاج {MIN_M5_BARS} شمعة M5 مغلقة على الأقل؛ المتوفر {len(m5)}")
    if len(m15) < 100 or len(h1) < 55:
        raise ValueError("بيانات M15/H1 غير كافية لاختبار GTC متعدد الأطر")

    split_timestamp = float(m5[int(len(m5) * 0.70)]["timestamp"])
    trades = []
    i = 0
    while i < len(m5) - 1:
        decision_close = float(m5[i]["timestamp"]) + M5_SECONDS
        closed_m15 = [b for b in m15 if float(b["timestamp"]) + M15_SECONDS <= decision_close]
        closed_h1 = [b for b in h1 if float(b["timestamp"]) + H1_SECONDS <= decision_close]
        signal = _analyze_closed(m5[:i + 1], closed_m15, closed_h1)
        if not signal:
            i += 1
            continue

        entry_index = i + 1
        net_points, exit_index, outcome, tp1_hit = _simulate(m5, entry_index, signal["side"])
        net_points -= float(cost_points)
        trades.append({
            "signal_index": i,
            "entry_timestamp": float(m5[entry_index]["timestamp"]),
            "side": signal["side"],
            "confidence": signal["confidence"],
            "net_points": net_points,
            "exit": outcome,
            "tp1_hit": tp1_hit,
        })
        # One open position at a time; no overlapping GTC trades.
        i = max(i + 1, exit_index + 1)

    train = [t for t in trades if t["entry_timestamp"] < split_timestamp]
    oos = [t for t in trades if t["entry_timestamp"] >= split_timestamp]
    result = {
        "strategy": "GTC STRUCTURE V2",
        "source": market_data.get("source", "provided OHLC"),
        "bars": {"m5": len(m5), "m15": len(m15), "h1": len(h1)},
        "window": {
            "start": m5[0].get("timestamp"),
            "end": m5[-1].get("timestamp"),
            "split_timestamp": split_timestamp,
        },
        "settings": {
            "point_size": POINT_SIZE,
            "sl_points": STOP_POINTS,
            "tp1_points": TP1_POINTS,
            "tp2_points": TP2_POINTS,
            "partial_per_target_pct": 50,
            "max_hold_m5_bars": MAX_HOLD_M5,
            "entry": "next M5 candle open after confirmed close",
            "same_candle_rule": "stop first",
            "cost_points": float(cost_points),
        },
        "full": _stats(trades),
        "train": _stats(train),
        "out_of_sample": _stats(oos),
        "limitations": [
            "OHLC-only simulation; historical spread, slippage, commission and news impact are not included unless represented by cost_points.",
            "Confidence is a technical evidence score, not a calibrated win probability.",
            "Each target closes 50% of the position; the stop remains fixed at its original 90-point distance.",
            "Signals are evaluated only after the M5 confirmation candle closes; entry is the next M5 open.",
        ],
        "trades": trades,
    }
    return result
