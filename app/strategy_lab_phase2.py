"""Second-phase research grid for YASS MATH FLOW.

This module is isolated from the live signal engine. It reuses the three
baseline signal definitions, then independently tests entry filters, ATR
stop distances, and TP1 R-multiples on chronological train/OOS splits.
"""
from app.strategy_lab import (
    STRATEGIES, MIN_BARS, HORIZON, COST_R, _signals, _stats
)


def _strict_confirmation(bars, i, sig):
    """Causal candle/trend quality filter using only the signal candle."""
    b = bars[i]
    closes = [x["close"] for x in bars[max(0, i-50):i+1]]
    def ema_last(values, period):
        if len(values) < period:
            return None
        alpha = 2.0 / (period + 1)
        value = sum(values[:period]) / period
        for price in values[period:]:
            value = alpha * price + (1-alpha) * value
        return value
    e20, e50 = ema_last(closes, 20), ema_last(closes, 50)
    if e20 is None or e50 is None:
        return False
    span = max(1e-12, b["high"] - b["low"])
    body = abs(b["close"] - b["open"]) / span
    close_pos = (b["close"] - b["low"]) / span
    if body < 0.40:
        return False
    if sig["side"] == "BUY":
        return e20 > e50 and b["close"] > e50 and b["close"] > b["open"] and close_pos >= 0.65
    return e20 < e50 and b["close"] < e50 and b["close"] < b["open"] and close_pos <= 0.35


def _simulate_variant(bars, entry_i, side, entry, risk, tp1_r, tp2_r, cost_r):
    stop = entry-risk if side == "BUY" else entry+risk
    tp1 = entry+(tp1_r*risk if side == "BUY" else -tp1_r*risk)
    tp2 = entry+(tp2_r*risk if side == "BUY" else -tp2_r*risk)
    hit1 = False
    last = min(len(bars)-1, entry_i+HORIZON)
    for j in range(entry_i, last+1):
        b = bars[j]
        sl = b["low"] <= (entry if hit1 else stop) if side == "BUY" else b["high"] >= (entry if hit1 else stop)
        one = b["high"] >= tp1 if side == "BUY" else b["low"] <= tp1
        two = b["high"] >= tp2 if side == "BUY" else b["low"] <= tp2
        # Conservative OHLC tie handling: stop is checked before targets.
        if sl:
            return (0.5*tp1_r if hit1 else -1.0)-cost_r, j, "BE" if hit1 else "SL", hit1
        if two:
            return (0.5*tp1_r+0.5*tp2_r)-cost_r, j, "TP2", True
        if one:
            hit1 = True
    move = (bars[last]["close"]-entry)/risk if side == "BUY" else (entry-bars[last]["close"])/risk
    return ((0.5*tp1_r+0.5*move) if hit1 else move)-cost_r, last, "TIME", hit1


def _run_one(bars, strategy, filter_mode, stop_mode, tp1_r, cost_r, start_index=MIN_BARS):
    signals = _signals(bars, strategy)
    rows = []
    i = max(MIN_BARS, start_index)
    while i < len(bars)-1:
        sig = signals[i]
        if not sig or (filter_mode == "strict" and not _strict_confirmation(bars, i, sig)):
            i += 1
            continue
        entry_i = i+1
        entry = bars[entry_i]["open"]
        atr_value = sig["atr"]
        if stop_mode == "atr_1.2":
            risk = 1.2 * atr_value
        elif stop_mode == "atr_1.5":
            risk = 1.5 * atr_value
        else:
            risk = sig["risk"]
        if risk <= 0:
            i += 1
            continue
        net, exit_i, outcome, tp1_hit = _simulate_variant(
            bars, entry_i, sig["side"], entry, risk, tp1_r, 2.5, cost_r
        )
        rows.append({"r": net, "side": sig["side"], "exit": outcome, "tp1_hit": tp1_hit})
        i = exit_i + 1
    return _stats(rows)


def run_phase2_grid(bars, cost_r=COST_R):
    """Return independent full/train/OOS results for 18 variants per strategy."""
    if len(bars) < MIN_BARS + 2:
        raise ValueError(f"Need at least {MIN_BARS+2} closed bars")
    split = int(len(bars)*0.70)
    results = {}
    for strategy, meta in STRATEGIES.items():
        variants = []
        for filter_mode in ("base", "strict"):
            for stop_mode in ("baseline", "atr_1.2", "atr_1.5"):
                for tp1_r in (1.0, 1.5, 2.0):
                    def run(sample):
                        return _run_one(sample, strategy, filter_mode, stop_mode, tp1_r, cost_r)
                    train = run(bars[:split])
                    # Keep pre-split bars only as indicator warm-up; count signals from split onward.
                    warm_start = max(0, split-MIN_BARS)
                    oos_bars = bars[warm_start:]
                    oos = _run_one(oos_bars, strategy, filter_mode, stop_mode, tp1_r,
                                   cost_r, start_index=split-warm_start)
                    full = run(bars)
                    variants.append({
                        "filter": filter_mode, "stop": stop_mode, "tp1_r": tp1_r,
                        "full": full, "train": train, "out_of_sample": oos,
                    })
        # Rank by OOS net R first, with PF as a tie-breaker; sample size remains visible.
        variants.sort(key=lambda x: (
            x["out_of_sample"]["net_r"],
            x["out_of_sample"]["profit_factor"] or 0,
            x["out_of_sample"]["trades"],
        ), reverse=True)
        results[strategy] = {"name": meta["name"], "variants": variants}
    return results



def run_structural_oos_audit(bars, cost_r=COST_R):
    """Detailed trade ledger for the fixed Structural strict OOS configuration."""
    from datetime import datetime, timezone
    if len(bars) < MIN_BARS + 10:
        raise ValueError(f"Need at least {MIN_BARS+10} closed bars")
    split = int(len(bars) * 0.70)
    warm_start = max(0, split - MIN_BARS)
    sample = bars[warm_start:]
    start_index = split - warm_start
    signals = _signals(sample, "structural")
    rows, details = [], []
    i = max(MIN_BARS, start_index)
    while i < len(sample) - 1:
        sig = signals[i]
        if not sig or not _strict_confirmation(sample, i, sig):
            i += 1
            continue
        entry_i = i + 1
        entry = sample[entry_i]["open"]
        risk = 1.2 * sig["atr"]
        if risk <= 0:
            i += 1
            continue
        net, exit_i, outcome, tp1_hit = _simulate_variant(
            sample, entry_i, sig["side"], entry, risk, 2.0, 2.5, cost_r
        )
        stop = entry - risk if sig["side"] == "BUY" else entry + risk
        tp1 = entry + (2.0*risk if sig["side"] == "BUY" else -2.0*risk)
        tp2 = entry + (2.5*risk if sig["side"] == "BUY" else -2.5*risk)
        def stamp(index):
            return datetime.fromtimestamp(sample[index]["timestamp"], timezone.utc).strftime("%Y-%m-%d %H:%M")
        details.append({
            "side": sig["side"], "entry_time": stamp(entry_i), "exit_time": stamp(exit_i),
            "entry": entry, "stop": stop, "tp1": tp1, "tp2": tp2,
            "risk": risk, "exit": outcome, "tp1_hit": tp1_hit, "net_r": net,
            "bars_held": exit_i-entry_i+1,
        })
        rows.append({"r": net, "side": sig["side"], "exit": outcome, "tp1_hit": tp1_hit})
        i = exit_i + 1
    stats = _stats(rows)
    buy_rows = [row for row in rows if row["side"] == "BUY"]
    sell_rows = [row for row in rows if row["side"] == "SELL"]
    stats.update({
        "buy_stats": _stats(buy_rows),
        "sell_stats": _stats(sell_rows),
        "bars": len(bars), "split_index": split, "oos_start": sample[start_index]["timestamp"],
        "oos_end": sample[-1]["timestamp"], "details": details,
        "filter": "strict", "stop": "atr_1.2", "tp1_r": 2.0, "tp2_r": 2.5,
        "cost_r": cost_r, "timezone": "UTC",
    })
    return stats

def run_asian_latest_completed_day(bars, cost_r=0.05, target_date=None):
    """Test the selected Asian setup on a specified or latest completed UTC trading day.

    Prior bars are retained only for indicators/range construction. Signals are
    counted only on the target date; exits are forcibly bounded to that date.
    """
    from datetime import datetime, timezone
    if len(bars) < MIN_BARS + 50:
        raise ValueError("بيانات الشموع السابقة غير كافية لبناء المؤشرات")
    today_utc = datetime.now(timezone.utc).date()
    requested_day = None
    if target_date:
        try:
            requested_day = datetime.strptime(str(target_date), "%Y-%m-%d").date()
        except ValueError:
            raise ValueError("صيغة التاريخ غير صحيحة؛ استخدم YYYY-MM-DD مثل 2026-12-22")
        if requested_day >= today_utc:
            raise ValueError("اختر يوماً سابقاً مكتملاً، وليس اليوم أو تاريخاً مستقبلياً")
    by_date = {}
    for idx, bar in enumerate(bars):
        day = datetime.fromtimestamp(bar["timestamp"], timezone.utc).date()
        by_date.setdefault(day, []).append(idx)
    candidates = []
    for day, indices in by_date.items():
        if day >= today_utc or (requested_day is not None and day != requested_day):
            continue
        day_bars = [bars[k] for k in indices]
        hours = [datetime.fromtimestamp(x["timestamp"], timezone.utc).hour for x in day_bars]
        # Require a completed session-day with Asian range, breakout window,
        # and substantial later-day coverage; skip weekends/holiday fragments.
        if len(indices) >= 30 and max(hours) >= 20 and any(7 <= h < 13 for h in hours):
            candidates.append((day, indices))
    if not candidates:
        if requested_day is not None:
            raise ValueError(f"لا تتوفر بيانات كافية ليوم {requested_day.isoformat()} في العينة الحالية؛ لم يتم استبداله بيوم آخر")
        raise ValueError("لم أجد يوماً تداولياً مكتملاً مناسباً في البيانات المتاحة")
    day, indices = max(candidates, key=lambda x: x[0])
    day_start, day_end = indices[0], indices[-1]
    signals = _signals(bars[:day_end+1], "asian")
    rows = []
    details = []
    i = day_start
    while i < day_end:
        sig = signals[i] if i < len(signals) else None
        if not sig:
            i += 1
            continue
        entry_i = i + 1
        if entry_i > day_end:
            break
        entry = bars[entry_i]["open"]
        risk = 1.2 * sig["atr"]
        if risk <= 0:
            i += 1
            continue
        net, exit_i, outcome, tp1_hit = _simulate_variant(
            bars[:day_end+1], entry_i, sig["side"], entry, risk, 1.5, 2.5, cost_r
        )
        rows.append({"r": net, "side": sig["side"], "exit": outcome, "tp1_hit": tp1_hit})
        details.append({
            "side": sig["side"], "entry_time": datetime.fromtimestamp(
                bars[entry_i]["timestamp"], timezone.utc).strftime("%H:%M"),
            "exit_time": datetime.fromtimestamp(
                bars[exit_i]["timestamp"], timezone.utc).strftime("%H:%M"),
            "outcome": outcome, "tp1_hit": tp1_hit, "net_r": net
        })
        i = exit_i + 1
    stats = _stats(rows)
    stats.update({"date": day.isoformat(), "bars": len(indices), "details": details,
                  "filter": "base", "stop": "atr_1.2", "tp1_r": 1.5,
                  "timezone": "UTC"})
    return stats



def run_asian_week(bars, start_date="2026-12-14", end_date="2026-12-18", cost_r=0.05):
    """Aggregate independent, day-bounded Asian Range tests for a UTC date range."""
    from datetime import datetime, timedelta
    start = datetime.strptime(start_date, "%Y-%m-%d").date()
    end = datetime.strptime(end_date, "%Y-%m-%d").date()
    if end < start or (end-start).days > 14:
        raise ValueError("نطاق الأسبوع غير صحيح")
    daily = []
    combined_rows = []
    missing = []
    day = start
    while day <= end:
        if day.weekday() < 5:
            try:
                result = run_asian_latest_completed_day(
                    bars, cost_r=cost_r, target_date=day.isoformat()
                )
                daily.append(result)
                for trade in result["details"]:
                    combined_rows.append({
                        "r": trade["net_r"], "side": trade["side"],
                        "exit": trade["outcome"], "tp1_hit": trade["tp1_hit"]
                    })
            except ValueError:
                missing.append(day.isoformat())
        day += timedelta(days=1)
    stats = _stats(combined_rows)
    stats.update({
        "start_date": start.isoformat(), "end_date": end.isoformat(),
        "daily": daily, "missing_days": missing,
        "bars_total": sum(x["bars"] for x in daily),
        "filter": "base", "stop": "atr_1.2", "tp1_r": 1.5,
        "timezone": "UTC"
    })
    return stats
