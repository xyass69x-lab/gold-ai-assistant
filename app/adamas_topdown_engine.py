"""Research-only top-down ADAMAS BRAIN. Never imported by live signal generation."""
from __future__ import annotations

from datetime import datetime, timezone

from app.adamas_context_engine import (
    _bias,
    _aggregate,
    _atr,
    analyze_adamas_context,
)


def _aggregate_calendar(bars, seconds):
    """Aggregate complete M30 candles into UTC calendar buckets only."""
    if seconds <= 0:
        return []
    buckets = {}
    for bar in bars:
        ts = int(bar["timestamp"])
        if seconds == 604800:
            dt = datetime.fromtimestamp(ts, timezone.utc)
            day_start = int(datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc).timestamp())
            start = day_start - dt.weekday() * 86400
        else:
            start = (ts // seconds) * seconds
        buckets.setdefault(start, []).append(bar)

    out = []
    starts = sorted(buckets)
    if seconds == 604800:
        # XAUUSD does not trade 24/7: a valid Monday-Friday week normally
        # contains about 230 M30 candles, not 336. The first bucket may be
        # truncated by the requested history window; the last bucket may be
        # the still-forming week. Exclude both. Accept completed weeks with
        # at least four observed weekdays and 160 M30 bars (allowing a
        # normal weekend closure and a weekday holiday/session interruption).
        for start in starts[1:-1]:
            chunk = sorted(buckets[start], key=lambda x: x["timestamp"])
            weekdays = {
                datetime.fromtimestamp(int(x["timestamp"]), timezone.utc).date()
                for x in chunk
                if datetime.fromtimestamp(int(x["timestamp"]), timezone.utc).weekday() < 5
            }
            if len(chunk) < 160 or len(weekdays) < 4:
                continue
            out.append({
                "timestamp": start,
                "open": chunk[0]["open"],
                "high": max(x["high"] for x in chunk),
                "low": min(x["low"] for x in chunk),
                "close": chunk[-1]["close"],
            })
        return out

    expected_count = seconds // 1800
    for start in starts:
        chunk = sorted(buckets[start], key=lambda x: x["timestamp"])
        expected = [start + 1800 * k for k in range(expected_count)]
        if [int(x["timestamp"]) for x in chunk] != expected:
            continue
        out.append({
            "timestamp": start,
            "open": chunk[0]["open"],
            "high": max(x["high"] for x in chunk),
            "low": min(x["low"] for x in chunk),
            "close": chunk[-1]["close"],
        })
    return out


def _timeframe_bias(bars, minimum=12):
    if len(bars) < minimum:
        return "NEUTRAL"
    return _bias(bars)[0]


def _last_completed_week_bias(weekly_bars):
    """Use exactly one last completed W1 candle: close vs open."""
    if not weekly_bars:
        return "NEUTRAL"
    candle = weekly_bars[-1]
    if candle["close"] > candle["open"]:
        return "BUY"
    if candle["close"] < candle["open"]:
        return "SELL"
    return "NEUTRAL"


def analyze_adamas_topdown(bars, m15_bars=None, m5_bars=None):
    """Use W1 as directional anchor, timeframe evidence as confirmations, and emit one M30 setup."""
    if len(bars) < 500:
        return {"side": None, "phase": "INSUFFICIENT_HISTORY"}

    weekly = _aggregate_calendar(bars, 7 * 86400)
    daily = _aggregate_calendar(bars, 86400)
    h4 = _aggregate(bars, 8)
    h1 = _aggregate(bars, 2)

    weekly_candle = weekly[-1] if weekly else None
    biases = {
        "w1": _last_completed_week_bias(weekly),
        "d1": _timeframe_bias(daily, 30),
        "h4": _timeframe_bias(h4, 40),
        "h1": _timeframe_bias(h1, 40),
        "m30": _timeframe_bias(bars, 100),
        "m15": _timeframe_bias(m15_bars or [], 100),
        "m5": _timeframe_bias(m5_bars or [], 100),
    }
    diag = {
        "timeframe_biases": biases,
        "completed_bars": {"w1": len(weekly), "d1": len(daily),
                           "h4": len(h4), "h1": len(h1), "m30": len(bars)},
        "w1_reference": ({
            "timestamp": weekly_candle["timestamp"],
            "open": weekly_candle["open"],
            "close": weekly_candle["close"],
            "method": "single last completed weekly candle; close > open = BUY, close < open = SELL",
        } if weekly_candle else None),
        "topdown_rule": "W1 sets direction; D1/H4/H1/M15/M5 are weighted confirmation evidence, not sequential mandatory gates; one matching M30 ADAMAS setup produces one entry",
        "lower_timeframe_bars": {"m15": len(m15_bars or []), "m5": len(m5_bars or [])},
    }

    weekly_side = biases["w1"]
    if weekly_side == "NEUTRAL":
        return {"side": None, "phase": "WAIT_W1_DIRECTION", "diagnostics": diag}

    # A single opposing or neutral timeframe never vetoes a setup by itself.
    # Require at least one net confirmation and at least one M15/M5 supporter.
    setup = analyze_adamas_context(bars)
    diag["base_phase"] = setup.get("phase")
    diag["base_diagnostics"] = setup.get("diagnostics", {})
    if setup.get("side") is None:
        return {"side": None, "phase": "WAIT_M30_ADAMAS", "diagnostics": diag}
    if setup["side"] != weekly_side:
        diag["setup_side"] = setup["side"]
        return {"side": None, "phase": "M30_AGAINST_W1", "diagnostics": diag}

    evidence_frames = ("d1", "h4", "h1", "m15", "m5")
    supporting = [tf for tf in evidence_frames if biases[tf] == weekly_side]
    opposing = [tf for tf in evidence_frames if biases[tf] not in (weekly_side, "NEUTRAL")]
    neutral = [tf for tf in evidence_frames if biases[tf] == "NEUTRAL"]
    confirmation_score = len(supporting) - len(opposing)
    lower_supporting = [tf for tf in ("m15", "m5") if biases[tf] == weekly_side]
    diag.update({
        "supporting_timeframes": supporting,
        "opposing_timeframes": opposing,
        "neutral_timeframes": neutral,
        "confirmation_score": confirmation_score,
        "aligned_higher_timeframes": sum(biases[tf] == weekly_side for tf in ("d1", "h4", "h1")),
    })
    if confirmation_score < 1 or not lower_supporting:
        return {"side": None, "phase": "WAIT_TIMEFRAME_CONFIRMATION", "diagnostics": diag}
    return {
        **setup,
        "diagnostics": {**diag, **setup.get("diagnostics", {}),
                        "timeframe_biases": biases,
                        "topdown_aligned_higher_timeframes": diag["aligned_higher_timeframes"]},
    }


def run_adamas_topdown_backtest(bars, m15_bars=None, m5_bars=None, cost_r=0.05, max_hold=24):
    if len(bars) < 1000:
        raise ValueError("يحتاج اختبار Top-Down إلى 1,000 شمعة M30 على الأقل")
    split = int(len(bars) * 0.70)
    trades, phases, bias_counts, conflicts = [], {}, {}, {}
    i = max(500, split)
    while i < len(bars) - 1:
        cutoff = int(bars[i]["timestamp"]) + 1800
        m15_slice = [b for b in (m15_bars or []) if int(b["timestamp"]) + 900 <= cutoff]
        m5_slice = [b for b in (m5_bars or []) if int(b["timestamp"]) + 300 <= cutoff]
        result = analyze_adamas_topdown(bars[:i + 1], m15_slice[-500:], m5_slice[-500:])
        phase = result.get("phase", "UNKNOWN")
        phases[phase] = phases.get(phase, 0) + 1
        diag = result.get("diagnostics", {})
        biases = diag.get("timeframe_biases", {})
        for tf, bias in biases.items():
            bias_counts.setdefault(tf, {"BUY": 0, "SELL": 0, "NEUTRAL": 0})
            bias_counts[tf][bias] = bias_counts[tf].get(bias, 0) + 1
        for tf in diag.get("opposing_timeframes", []):
            conflicts[tf] = conflicts.get(tf, 0) + 1

        if result.get("side") not in ("BUY", "SELL"):
            i += 1
            continue

        side = result["side"]
        entry_i = i + 1
        entry = bars[entry_i]["open"]
        risk = 1.2 * diag.get("atr", _atr(bars[:i + 1]))
        if not risk or risk <= 0:
            i += 1
            continue
        sl = entry - risk if side == "BUY" else entry + risk
        tp1 = entry + 2 * risk if side == "BUY" else entry - 2 * risk
        tp2 = entry + 2.5 * risk if side == "BUY" else entry - 2.5 * risk
        hit_tp1 = False
        end = min(len(bars) - 1, entry_i + max_hold)
        outcome = "TIME"
        net = None
        for j in range(entry_i, end + 1):
            bar = bars[j]
            stop_hit = bar["low"] <= (entry if hit_tp1 else sl) if side == "BUY" else bar["high"] >= (entry if hit_tp1 else sl)
            tp1_hit = bar["high"] >= tp1 if side == "BUY" else bar["low"] <= tp1
            tp2_hit = bar["high"] >= tp2 if side == "BUY" else bar["low"] <= tp2
            if stop_hit:
                net = (1.0 if hit_tp1 else -1.0) - cost_r
                outcome = "BE" if hit_tp1 else "SL"
                end = j
                break
            if tp2_hit:
                hit_tp1 = True
                net = 2.25 - cost_r
                outcome = "TP2"
                end = j
                break
            if tp1_hit:
                hit_tp1 = True
        if net is None:
            move = (bars[end]["close"] - entry) / risk if side == "BUY" else (entry - bars[end]["close"]) / risk
            net = (1 + 0.5 * move if hit_tp1 else move) - cost_r
        exit_price = sl if outcome == "SL" else entry if outcome == "BE" else tp2 if outcome == "TP2" else bars[end]["close"]
        trades.append({
            "side": side, "entry_time": bars[entry_i]["timestamp"],
            "exit_time": bars[end]["timestamp"], "entry": entry, "stop": sl,
            "tp1": tp1, "tp2": tp2, "exit_price": exit_price,
            "outcome": outcome, "tp1_hit": hit_tp1, "net_r": net,
            "timeframe_biases": biases,
        })
        i = end + 1

    gross_wins = sum(t["net_r"] for t in trades if t["net_r"] > 0)
    gross_losses = abs(sum(t["net_r"] for t in trades if t["net_r"] < 0))
    equity = peak = drawdown = 0.0
    for trade in trades:
        equity += trade["net_r"]
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    return {
        "bars": len(bars), "split_index": split,
        "oos_candles_evaluated": sum(phases.values()),
        "phase_counts": phases, "topdown_conflicts": conflicts,
        "timeframe_bias_counts": bias_counts, "trades": trades,
        "oos_trades": len(trades),
        "tp1_success": sum(t["tp1_hit"] for t in trades),
        "losses_before_tp1": sum(t["outcome"] == "SL" for t in trades),
        "buy": sum(t["side"] == "BUY" for t in trades),
        "sell": sum(t["side"] == "SELL" for t in trades),
        "net_r": sum(t["net_r"] for t in trades),
        "profit_factor": gross_wins / gross_losses if gross_losses else (99.0 if gross_wins else None),
        "max_drawdown_r": drawdown,
        "m30_gap_count": sum(1 for a, b in zip(bars, bars[1:]) if int(b["timestamp"]) - int(a["timestamp"]) != 1800),
        "m30_first_timestamp": bars[0]["timestamp"],
        "m30_last_timestamp": bars[-1]["timestamp"],
        "method": "W1>D1>H4>H1>M30; completed UTC bars only; 70/30 chronological OOS; next-open entry; SL-first; TP1 2R 50%; TP2 2.5R; cost 0.05R",
    }
