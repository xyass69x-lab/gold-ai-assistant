"""Three independent XAU/USD M30 research strategies.
All signals use closed OHLC candles and enter at the next candle open.
VWAP falls back to a session typical-price mean when source volume is absent.
"""
from __future__ import annotations
from collections import defaultdict
from datetime import datetime, timezone
from app.quant_engine import ema, atr

MIN_BARS = 220
HORIZON = 24
COST_R = 0.05
STRATEGIES = {
    "vwap_ema": {"name": "VWAP + EMA Pullback", "mark": "🔵"},
    "structural": {"name": "Structural Breakout Retest", "mark": "🟠"},
    "asian": {"name": "Asian Range Breakout", "mark": "🟣"},
}


def _session_vwap(bars):
    buckets = defaultdict(list)
    for i, b in enumerate(bars):
        day = datetime.fromtimestamp(b.get("timestamp", 0), timezone.utc).date()
        typical = (b["high"] + b["low"] + b["close"]) / 3
        vol = b.get("volume")
        weight = vol if isinstance(vol, (int, float)) and vol > 0 else 1.0
        buckets[day].append((i, typical, weight))
    out = [None] * len(bars)
    for rows in buckets.values():
        total_pv = total_v = 0.0
        for i, price, weight in rows:
            total_pv += price * weight
            total_v += weight
            out[i] = total_pv / total_v
    return out


def _signals(bars, strategy):
    n = len(bars)
    closes = [b["close"] for b in bars]
    e20, e50 = ema(closes, 20), ema(closes, 50)
    av = atr(bars)
    vwap = _session_vwap(bars) if strategy == "vwap_ema" else None
    # Build the UTC Asian-session range for each date, using 00:00–06:59 UTC.
    asia = defaultdict(lambda: {"high": None, "low": None})
    if strategy == "asian":
        for b in bars:
            dt = datetime.fromtimestamp(b.get("timestamp", 0), timezone.utc)
            if 0 <= dt.hour < 7:
                d = asia[dt.date()]
                d["high"] = b["high"] if d["high"] is None else max(d["high"], b["high"])
                d["low"] = b["low"] if d["low"] is None else min(d["low"], b["low"])
    signals = [None] * n
    for i in range(max(MIN_BARS, 50), n - 1):
        b, p = bars[i], bars[i - 1]
        if av[i] is None or av[i] <= 0 or e20[i] is None or e50[i] is None:
            continue
        side = None
        risk = None
        if strategy == "vwap_ema":
            # Session VWAP reclaim with EMA trend alignment and a directional close.
            if vwap[i] is None or vwap[i-1] is None:
                continue
            bull = (p["close"] <= vwap[i-1] and b["close"] > vwap[i]
                    and e20[i] > e50[i] and b["close"] > e50[i]
                    and b["close"] > b["open"])
            bear = (p["close"] >= vwap[i-1] and b["close"] < vwap[i]
                    and e20[i] < e50[i] and b["close"] < e50[i]
                    and b["close"] < b["open"])
            if bull: side = "BUY"
            elif bear: side = "SELL"
            if side:
                swing = min(x["low"] for x in bars[i-7:i+1]) if side == "BUY" else max(x["high"] for x in bars[i-7:i+1])
                risk = max(1.2 * av[i], b["close"] - swing + .10*av[i] if side == "BUY" else swing - b["close"] + .10*av[i])
        elif strategy == "structural":
            # Previous candle closes beyond the prior 20-bar range; current candle retests and reclaims it.
            if i < 22: continue
            level_hi = max(x["high"] for x in bars[i-21:i-1])
            level_lo = min(x["low"] for x in bars[i-21:i-1])
            broke_up = p["close"] > level_hi
            broke_dn = p["close"] < level_lo
            if broke_up and b["low"] <= level_hi + .20*av[i] and b["close"] > level_hi and b["close"] > b["open"]:
                side = "BUY"
                risk = max(1.2*av[i], b["close"] - min(level_hi, b["low"]) + .10*av[i])
            elif broke_dn and b["high"] >= level_lo - .20*av[i] and b["close"] < level_lo and b["close"] < b["open"]:
                side = "SELL"
                risk = max(1.2*av[i], max(level_lo, b["high"]) - b["close"] + .10*av[i])
        elif strategy == "asian":
            dt = datetime.fromtimestamp(b.get("timestamp", 0), timezone.utc)
            band = asia.get(dt.date())
            if not band or band["high"] is None or not (7 <= dt.hour < 13):
                continue
            width = band["high"] - band["low"]
            if width <= 0 or width > 4.0*av[i]:
                continue
            if b["close"] > band["high"] and b["close"] > b["open"] and b["close"] >= b["low"] + .65*(b["high"]-b["low"]):
                side = "BUY"
                risk = max(1.2*av[i], min(width*.55, 2.5*av[i]))
            elif b["close"] < band["low"] and b["close"] < b["open"] and b["close"] <= b["low"] + .35*(b["high"]-b["low"]):
                side = "SELL"
                risk = max(1.2*av[i], min(width*.55, 2.5*av[i]))
        if side and risk and risk <= 3.0*av[i]:
            signals[i] = {"side": side, "risk": risk, "price": b["close"], "atr": av[i]}
    return signals


def _simulate(bars, entry_i, side, entry, risk, cost_r):
    stop = entry-risk if side == "BUY" else entry+risk
    tp1 = entry+(1.5*risk if side == "BUY" else -1.5*risk)
    tp2 = entry+(2.5*risk if side == "BUY" else -2.5*risk)
    hit1 = False
    last = min(len(bars)-1, entry_i+HORIZON)
    for j in range(entry_i, last+1):
        b = bars[j]
        sl = b["low"] <= (entry if hit1 else stop) if side == "BUY" else b["high"] >= (entry if hit1 else stop)
        one = b["high"] >= tp1 if side == "BUY" else b["low"] <= tp1
        two = b["high"] >= tp2 if side == "BUY" else b["low"] <= tp2
        if sl:
            return (0.75 if hit1 else -1.0)-cost_r, j, "BE" if hit1 else "SL", hit1
        if two:
            return 2.0-cost_r, j, "TP2", True
        if one:
            hit1 = True
    move = (bars[last]["close"]-entry)/risk if side == "BUY" else (entry-bars[last]["close"])/risk
    return ((.75+.5*move) if hit1 else move)-cost_r, last, "TIME", hit1


def _stats(rows):
    values = [x["r"] for x in rows]
    gross_profit = sum(x for x in values if x > 0)
    gross_loss = abs(sum(x for x in values if x < 0))
    equity = peak = dd = 0.0
    for x in values:
        equity += x
        peak = max(peak, equity)
        dd = max(dd, peak-equity)
    wins = sum(bool(x.get("tp1_hit")) for x in rows)
    losses = sum(x["exit"] == "SL" and not x.get("tp1_hit", False) for x in rows)
    return {
        "trades": len(rows), "wins": wins, "losses": losses,
        "win_rate": 100*wins/(wins+losses) if wins+losses else None,
        "net_r": sum(values),
        "profit_factor": gross_profit/gross_loss if gross_loss else (99.0 if gross_profit else None),
        "max_drawdown_r": dd,
        "buy": sum(x["side"] == "BUY" for x in rows),
        "sell": sum(x["side"] == "SELL" for x in rows),
        "tp2": sum(x["exit"] == "TP2" for x in rows),
        "stop": sum(x["exit"] == "SL" for x in rows),
        "breakeven": sum(x["exit"] == "BE" for x in rows),
        "time": sum(x["exit"] == "TIME" for x in rows),
        "tp1_success": sum(bool(x.get("tp1_hit")) for x in rows),
        "loss_before_tp1": sum(x["exit"] == "SL" and not x.get("tp1_hit", False) for x in rows),
        "excluded_no_tp1": sum(x["exit"] == "TIME" and not x.get("tp1_hit", False) for x in rows),
    }


def run_strategy_backtest(bars, strategy, cost_r=COST_R):
    if strategy not in STRATEGIES:
        raise ValueError("Unknown strategy")
    if len(bars) < MIN_BARS+2:
        raise ValueError(f"Need at least {MIN_BARS+2} closed bars")
    signals = _signals(bars, strategy)
    rows = []
    i = MIN_BARS
    while i < len(bars)-1:
        sig = signals[i]
        if not sig:
            i += 1
            continue
        entry_i = i+1
        entry = bars[entry_i]["open"]
        net, exit_i, outcome, tp1_hit = _simulate(bars, entry_i, sig["side"], entry, sig["risk"], cost_r)
        rows.append({"r": net, "side": sig["side"], "exit": outcome, "tp1_hit": tp1_hit})
        i = exit_i+1
    stats = _stats(rows)
    stats.update({
        "key": strategy, "name": STRATEGIES[strategy]["name"], "mark": STRATEGIES[strategy]["mark"],
        "bars": len(bars), "cost_r": cost_r,
        "warning": "OHLC-only simulation; no historical spread/slippage/news or order-book data. VWAP uses volume when available, otherwise session typical-price mean proxy."
    })
    return stats


def run_three_strategy_backtest(bars, cost_r=COST_R):
    results = {}
    for key in STRATEGIES:
        full = run_strategy_backtest(bars, key, cost_r)
        split = int(len(bars)*.70)
        train = run_strategy_backtest(bars[:split], key, cost_r)
        test = run_strategy_backtest(bars[max(0, split-MIN_BARS):], key, cost_r)
        results[key] = {
            "full": full,
            "train": train,
            "out_of_sample": test,
        }
    return results



def run_structural_fixed_points_test(bars, max_hold=24):
    """Re-measure the existing Structural Breakout Retest signals with fixed point exits.
    Signal generation is unchanged; only SL/TP measurement differs.
    100 points = $10 on the tested XAU/USD quote convention.
    """
    if len(bars) < MIN_BARS + 2:
        raise ValueError(f"Need at least {MIN_BARS+2} closed bars")
    signals = _signals(bars, "structural")

    def evaluate(sample):
        rows = []
        i = MIN_BARS
        while i < len(sample) - 1:
            sig = signals[i] if sample is bars else None
            if sample is not bars:
                break
            if not sig:
                i += 1
                continue
            entry_i = i + 1
            entry = bars[entry_i]["open"]
            side = sig["side"]
            if side == "BUY":
                stop, targets = entry - 12.0, [entry + 10.0, entry + 15.0, entry + 25.0]
            else:
                stop, targets = entry + 12.0, [entry - 10.0, entry - 15.0, entry - 25.0]
            remaining = 3
            pnl = 0.0
            tp_hits = [False, False, False]
            last = min(len(bars)-1, entry_i + max_hold)
            exit_i = last
            outcome = "TIME"
            for j in range(entry_i, last + 1):
                candle = bars[j]
                stop_hit = candle["low"] <= stop if side == "BUY" else candle["high"] >= stop
                if stop_hit:
                    pnl -= 12.0 * remaining / 3.0
                    remaining = 0
                    exit_i, outcome = j, "SL"
                    break
                for k, target in enumerate(targets):
                    if not tp_hits[k]:
                        hit = candle["high"] >= target if side == "BUY" else candle["low"] <= target
                        if hit:
                            tp_hits[k] = True
                            pnl += [10.0, 15.0, 25.0][k] / 3.0
                            remaining -= 1
                if remaining == 0:
                    exit_i, outcome = j, "TP3"
                    break
            if remaining:
                close = bars[exit_i]["close"]
                move = (close-entry) if side == "BUY" else (entry-close)
                pnl += move * remaining / 3.0
            rows.append({"pnl": pnl, "r": pnl / 12.0, "side": side, "tp1": tp_hits[0],
                         "tp2": tp_hits[1], "tp3": tp_hits[2], "exit": outcome})
            i = exit_i + 1
        gross_profit = sum(x["pnl"] for x in rows if x["pnl"] > 0)
        gross_loss = abs(sum(x["pnl"] for x in rows if x["pnl"] < 0))
        equity = peak = dd = 0.0
        for x in rows:
            equity += x["r"]
            peak = max(peak, equity)
            dd = max(dd, peak-equity)
        return {
            "trades": len(rows), "tp1": sum(x["tp1"] for x in rows),
            "tp2": sum(x["tp2"] for x in rows), "tp3": sum(x["tp3"] for x in rows),
            "net_usd": sum(x["pnl"] for x in rows), "net_r": sum(x["r"] for x in rows),
            "profit_factor": gross_profit/gross_loss if gross_loss else (99.0 if gross_profit else None),
            "max_drawdown_r": dd, "buy": sum(x["side"] == "BUY" for x in rows),
            "sell": sum(x["side"] == "SELL" for x in rows),
        }

    split = int(len(bars) * 0.70)
    full = evaluate(bars)
    # For train/OOS, recompute signals within each period, retaining the original signal rules.
    def period_stats(period_bars):
        nonlocal signals
        old_bars, old_signals = bars, signals
        bars_local = period_bars
        bars = bars_local
        signals = _signals(bars, "structural")
        result = evaluate(bars)
        bars, signals = old_bars, old_signals
        return result
    return {"bars": len(bars), "full": full,
            "train": period_stats(bars[:split]),
            "oos": period_stats(bars[max(0, split-MIN_BARS):])}
