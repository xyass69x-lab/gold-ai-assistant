"""AMD + IFVG research strategy for XAUUSD M30.

Strict causal sequence:
Accumulation -> Manipulation -> IFVG inversion -> Retest -> Distribution.
Only closed bars are accepted. This module is isolated for research testing.
"""
from __future__ import annotations

from math import isfinite

DEFAULTS = {
    "range_bars": 12,
    "max_range_atr": 2.5,
    "sweep_max_wait": 18,
    "fvg_max_wait": 8,
    "inversion_max_wait": 8,
    "retest_max_wait": 8,
    "max_sequence_bars": 42,
    "distribution_body_atr": 0.60,
    "stop_buffer_atr": 0.20,
    "tp1_r": 1.5,
    "tp2_r": 2.5,
    "trade_horizon": 24,
    "cost_r": 0.05,
}


def _atr(bars, end, period=14):
    start = max(0, end - period + 1)
    vals = []
    for k in range(start, end + 1):
        prev = bars[k - 1]["close"] if k else bars[k]["close"]
        b = bars[k]
        vals.append(max(b["high"] - b["low"], abs(b["high"] - prev), abs(b["low"] - prev)))
    return sum(vals) / len(vals) if vals else 0.0


def _valid_bar(b):
    try:
        vals = [float(b[k]) for k in ("open", "high", "low", "close")]
        return all(isfinite(x) and x > 0 for x in vals) and vals[1] >= max(vals[0], vals[3]) and vals[2] <= min(vals[0], vals[3])
    except (KeyError, TypeError, ValueError):
        return False


def _find_setup(bars, i, cfg):
    """Return a setup only when distribution is confirmed on bar i."""
    n = len(bars)
    if i < max(20, cfg["range_bars"] + 14) or i >= n:
        return None
    b = bars
    atr_now = _atr(b, i)
    if atr_now <= 0:
        return None

    first_sweep = max(cfg["range_bars"] + 14, i - cfg["max_sequence_bars"])
    # Most recent completed candidate takes precedence.
    for sweep_i in range(i - 4, first_sweep - 1, -1):
        if sweep_i < cfg["range_bars"] + 14:
            continue
        base = b[sweep_i - cfg["range_bars"]:sweep_i]
        range_high = max(x["high"] for x in base)
        range_low = min(x["low"] for x in base)
        sweep_atr = _atr(b, sweep_i)
        if sweep_atr <= 0 or range_high - range_low > cfg["max_range_atr"] * sweep_atr:
            continue

        sw = b[sweep_i]
        buy_sweep = sw["low"] < range_low and sw["close"] > range_low
        sell_sweep = sw["high"] > range_high and sw["close"] < range_high
        if not (buy_sweep or sell_sweep):
            continue
        side = "BUY" if buy_sweep else "SELL"
        sweep_extreme = sw["low"] if side == "BUY" else sw["high"]

        fvg_i = None
        zone_low = zone_high = None
        fvg_end = min(i, sweep_i + cfg["fvg_max_wait"])
        for j in range(sweep_i + 1, fvg_end + 1):
            if j < 2:
                continue
            if side == "BUY":
                # Bearish FVG: gap between high[j] and low[j-2].
                if b[j]["high"] < b[j-2]["low"]:
                    fvg_i, zone_low, zone_high = j, b[j]["high"], b[j-2]["low"]
                    break
            else:
                # Bullish FVG: gap between high[j-2] and low[j].
                if b[j]["low"] > b[j-2]["high"]:
                    fvg_i, zone_low, zone_high = j, b[j-2]["high"], b[j]["low"]
                    break
        if fvg_i is None:
            continue

        inversion_i = None
        inversion_end = min(i, fvg_i + cfg["inversion_max_wait"])
        for j in range(fvg_i + 1, inversion_end + 1):
            if (side == "BUY" and b[j]["close"] > zone_high) or (side == "SELL" and b[j]["close"] < zone_low):
                inversion_i = j
                break
        if inversion_i is None:
            continue

        retest_i = None
        retest_end = min(i, inversion_i + cfg["retest_max_wait"])
        for j in range(inversion_i + 1, retest_end + 1):
            if side == "BUY":
                touched = b[j]["low"] <= zone_high and b[j]["close"] >= zone_high
            else:
                touched = b[j]["high"] >= zone_low and b[j]["close"] <= zone_low
            if touched:
                retest_i = j
                break
        if retest_i is None or retest_i >= i:
            continue

        dist = b[i]
        rng = max(1e-9, dist["high"] - dist["low"])
        body = abs(dist["close"] - dist["open"])
        body_ratio = body / rng
        dist_atr = _atr(b, i)
        prior = b[max(retest_i + 1, i - 5):i]
        if not prior:
            continue
        if side == "BUY":
            distribution = (
                dist["close"] > dist["open"]
                and body >= cfg["distribution_body_atr"] * dist_atr
                and dist["close"] > max(x["high"] for x in prior)
            )
        else:
            distribution = (
                dist["close"] < dist["open"]
                and body >= cfg["distribution_body_atr"] * dist_atr
                and dist["close"] < min(x["low"] for x in prior)
            )
        if not distribution:
            continue

        risk = (dist["close"] - sweep_extreme + cfg["stop_buffer_atr"] * dist_atr) if side == "BUY" else (sweep_extreme - dist["close"] + cfg["stop_buffer_atr"] * dist_atr)
        if risk <= 0:
            continue
        entry = dist["close"]
        stop = entry - risk if side == "BUY" else entry + risk

        # Heuristic confluence score (not a statistically calibrated win probability).
        range_ratio = (range_high - range_low) / max(1e-9, cfg["max_range_atr"] * sweep_atr)
        sweep_depth = ((range_low - sw["low"]) if side == "BUY" else (sw["high"] - range_high)) / sweep_atr
        fvg_size_atr = (zone_high - zone_low) / sweep_atr
        compression_component = max(0.0, min(1.0, 1.0 - range_ratio))
        sweep_component = max(0.0, min(1.0, sweep_depth / 0.75))
        fvg_component = max(0.0, min(1.0, fvg_size_atr / 0.50))
        distribution_component = max(0.0, min(1.0, (body / max(1e-9, dist_atr)) / 1.50))
        confidence = round(65 + 8 * compression_component + 7 * sweep_component + 5 * fvg_component + 10 * distribution_component)
        confidence = max(65, min(95, confidence))
        tp1 = entry + cfg["tp1_r"] * risk if side == "BUY" else entry - cfg["tp1_r"] * risk
        tp2 = entry + cfg["tp2_r"] * risk if side == "BUY" else entry - cfg["tp2_r"] * risk
        return {
            "side": side, "entry": entry, "price": entry, "stop": stop,
            "tp1": tp1, "tp2": tp2, "risk": risk, "atr": dist_atr,
            "score": confidence, "confidence": confidence, "candle_at": b[i]["timestamp"],
            "factors": {
                "strategy": "AMD + IFVG",
                "sequence": "Accumulation → Manipulation → IFVG → Retest → Distribution",
                "accumulation_range_high": round(range_high, 3),
                "accumulation_range_low": round(range_low, 3),
                "manipulation": "سحب قاع النطاق" if side == "BUY" else "سحب قمة النطاق",
                "ifvg_zone": [round(zone_low, 3), round(zone_high, 3)],
                "ifvg_inversion_bar": inversion_i,
                "ifvg_retest_bar": retest_i,
                "distribution_body_atr": round(body / max(1e-9, dist_atr), 2),
                "confidence_components": {
                    "accumulation_compression": round(compression_component, 2),
                    "manipulation_sweep": round(sweep_component, 2),
                    "ifvg_quality": round(fvg_component, 2),
                    "distribution_strength": round(distribution_component, 2),
                },
                "confidence_type": "heuristic_confluence_not_calibrated_probability",
                "closed_candle_only": True,
                "volume_or_orderflow_claim": "غير مستخدم؛ تأكيد سعري من OHLC فقط",
            }
        }
    return None


def analyze(bars, config=None):
    cfg = {**DEFAULTS, **(config or {})}
    if len(bars) < 40 or not all(_valid_bar(x) for x in bars[-min(len(bars), 50):]):
        return None
    # Last bar is treated as the latest fully closed bar by the caller.
    return _find_setup(bars, len(bars) - 1, cfg)


def _simulate(bars, entry_i, signal, cfg, max_end=None):
    side, entry, risk = signal["side"], bars[entry_i]["open"], signal["risk"]
    stop = entry - risk if side == "BUY" else entry + risk
    tp1 = entry + cfg["tp1_r"] * risk if side == "BUY" else entry - cfg["tp1_r"] * risk
    tp2 = entry + cfg["tp2_r"] * risk if side == "BUY" else entry - cfg["tp2_r"] * risk
    half_tp1 = False
    exit_i = min(len(bars) - 1, entry_i + cfg["trade_horizon"], max_end if max_end is not None else len(bars) - 1)
    r = None
    for j in range(entry_i, exit_i + 1):
        x = bars[j]
        stop_hit = x["low"] <= (entry if half_tp1 else stop) if side == "BUY" else x["high"] >= (entry if half_tp1 else stop)
        one_hit = x["high"] >= tp1 if side == "BUY" else x["low"] <= tp1
        two_hit = x["high"] >= tp2 if side == "BUY" else x["low"] <= tp2
        # Conservative OHLC ordering: if stop and target are both touched, stop is assumed first.
        if stop_hit:
            r = (0.5 * cfg["tp1_r"]) if half_tp1 else -1.0
            exit_i = j
            break
        if two_hit:
            r = cfg["tp1_r"] * 0.5 + cfg["tp2_r"] * 0.5
            half_tp1 = True
            exit_i = j
            break
        if one_hit and not half_tp1:
            half_tp1 = True
    if r is None:
        close = bars[exit_i]["close"]
        move_r = (close - entry) / risk if side == "BUY" else (entry - close) / risk
        r = (cfg["tp1_r"] * 0.5 + move_r * 0.5) if half_tp1 else move_r
    return {"r": r - cfg["cost_r"], "tp1_hit": half_tp1, "exit_index": exit_i}


def _stats(trades, sample):
    gross_win = sum(max(0.0, x["r"]) for x in trades)
    gross_loss = abs(sum(min(0.0, x["r"]) for x in trades))
    eq = peak = dd = 0.0
    for x in trades:
        eq += x["r"]
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return {
        "trades": len(trades),
        "tp1_hits": sum(1 for x in trades if x["tp1_hit"]),
        "tp1_success_pct": 100 * sum(1 for x in trades if x["tp1_hit"]) / len(trades) if trades else None,
        "net_r": sum(x["r"] for x in trades),
        "profit_factor": gross_win / gross_loss if gross_loss else (None if not gross_win else 99.0),
        "max_drawdown_r": dd,
        "sample_bars": sample,
        "buy": sum(1 for x in trades if x["side"] == "BUY"),
        "sell": sum(1 for x in trades if x["side"] == "SELL"),
    }


def _run_range(bars, cfg, start_i, end_i):
    """Run one isolated chronological segment; trades cannot cross its boundary."""
    trades = []
    i = max(start_i, 40, cfg["range_bars"] + 15)
    segment_last = end_i - 1
    while i < segment_last:
        signal = _find_setup(bars[:i + 1], i, cfg)
        if not signal:
            i += 1
            continue
        entry_i = i + 1
        if entry_i > segment_last:
            break
        trade = _simulate(bars, entry_i, signal, cfg, max_end=segment_last)
        trade["side"] = signal["side"]
        trade["entry_index"] = entry_i
        trades.append(trade)
        i = max(entry_i, trade["exit_index"] + 1)
    return trades


def run_backtest(bars, config=None):
    cfg = {**DEFAULTS, **(config or {})}
    if len(bars) < 80:
        raise ValueError("نحتاج 80 شمعة M30 مغلقة على الأقل")
    ordered = sorted(bars, key=lambda x: x["timestamp"])
    split = int(len(ordered) * 0.70)
    full_trades = _run_range(ordered, cfg, 0, len(ordered))
    train_trades = _run_range(ordered, cfg, 0, split)
    oos_trades = _run_range(ordered, cfg, split, len(ordered))
    return {
        "strategy": "AMD + IFVG only",
        "cost_r": cfg["cost_r"],
        "split": "chronological 70% train / 30% out-of-sample; isolated segment simulations",
        **{
            "full": _stats(full_trades, len(ordered)),
            "train": _stats(train_trades, split),
            "out_of_sample": _stats(oos_trades, len(ordered) - split),
        },
        "by_side": {
            side: _stats([t for t in full_trades if t["side"] == side], len(ordered))
            for side in ("BUY", "SELL")
        },
    }
