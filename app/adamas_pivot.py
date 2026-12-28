"""ADAMAS SMC + Pivot/Camarilla confluence engine for YASS MATH FLOW.

All decisions use completed OHLC bars only. This is a rule-based price-action
proxy; it does not claim to identify actual bank orders or exchange order flow.
"""
from datetime import datetime, timezone
from math import isfinite


def _ema(values, period):
    if len(values) < period:
        return None
    alpha = 2.0 / (period + 1)
    value = sum(values[:period]) / period
    for price in values[period:]:
        value = alpha * price + (1 - alpha) * value
    return value


def _atr(bars, period=14):
    if len(bars) < period + 1:
        return None
    tr = []
    for i, b in enumerate(bars):
        prev = bars[i - 1]["close"] if i else b["close"]
        tr.append(max(b["high"] - b["low"], abs(b["high"] - prev), abs(b["low"] - prev)))
    return sum(tr[-period:]) / period


def _confirmed_swings(bars, left=2, right=2):
    highs, lows = [], []
    # A pivot is only usable after its right-hand confirmation candles have closed.
    for i in range(left, len(bars) - right):
        h, l = bars[i]["high"], bars[i]["low"]
        window = bars[i-left:i+right+1]
        if all(h >= x["high"] for j, x in enumerate(window) if j != left):
            highs.append((i, h))
        if all(l <= x["low"] for j, x in enumerate(window) if j != left):
            lows.append((i, l))
    return highs, lows


def _daily_pivots(bars, current_day):
    previous = [b for b in bars if datetime.fromtimestamp(
        b["timestamp"], timezone.utc).date() < current_day]
    if not previous:
        return {}
    last_day = datetime.fromtimestamp(previous[-1]["timestamp"], timezone.utc).date()
    day_bars = [b for b in previous if datetime.fromtimestamp(
        b["timestamp"], timezone.utc).date() == last_day]
    if not day_bars:
        return {}
    h = max(x["high"] for x in day_bars)
    l = min(x["low"] for x in day_bars)
    c = day_bars[-1]["close"]
    pp = (h + l + c) / 3.0
    width = h - l
    return {
        "PP": pp, "R1": 2*pp-l, "R2": pp+width, "R3": h+2*(pp-l),
        "S1": 2*pp-h, "S2": pp-width, "S3": l-2*(h-pp),
        "CR1": c + width*1.1/12, "CR2": c + width*1.1/6,
        "CR3": c + width*1.1/4, "CR4": c + width*1.1/2,
        "CS1": c - width*1.1/12, "CS2": c - width*1.1/6,
        "CS3": c - width*1.1/4, "CS4": c - width*1.1/2,
        "source_day": last_day.isoformat(),
    }


def analyze_adamas_pivot(bars, min_score=78):
    """Return a selective BUY/SELL setup, or None when required confluence is absent."""
    if len(bars) < 230:
        return None
    b = bars[-1]
    closes = [x["close"] for x in bars]
    atr = _atr(bars)
    e20, e50 = _ema(closes[-80:], 20), _ema(closes[-100:], 50)
    if not atr or atr <= 0 or e20 is None or e50 is None:
        return None

    highs, lows = _confirmed_swings(bars[-100:], 2, 2)
    if len(highs) < 2 or len(lows) < 2:
        return None
    sh1, sh2 = highs[-2][1], highs[-1][1]
    sl1, sl2 = lows[-2][1], lows[-1][1]
    bullish_structure = sh2 > sh1 and sl2 > sl1
    bearish_structure = sh2 < sh1 and sl2 < sl1
    prior_high = max(x["high"] for x in bars[-21:-1])
    prior_low = min(x["low"] for x in bars[-21:-1])
    sweep_low = b["low"] < prior_low and b["close"] > prior_low
    sweep_high = b["high"] > prior_high and b["close"] < prior_high
    bos_up = b["close"] > sh2
    bos_down = b["close"] < sl2

    span = max(1e-9, b["high"] - b["low"])
    body_ratio = abs(b["close"] - b["open"]) / span
    close_pos = (b["close"] - b["low"]) / span
    bullish_confirm = b["close"] > b["open"] and body_ratio >= .35 and close_pos >= .62
    bearish_confirm = b["close"] < b["open"] and body_ratio >= .35 and close_pos <= .38

    # Recent opposite candle before a directional displacement is the OB proxy.
    bull_ob = bear_ob = None
    bull_fvg = bear_fvg = False
    tolerance = max(atr*.18, b["close"]*.00015)
    lookback = min(12, len(bars)-3)
    for j in range(len(bars)-2, len(bars)-lookback-2, -1):
        x, nxt = bars[j], bars[j+1]
        if bull_ob is None and x["close"] < x["open"] and nxt["close"] > nxt["open"] and (nxt["high"]-nxt["low"]) >= .75*atr:
            bull_ob = (x["low"], x["high"])
        if bear_ob is None and x["close"] > x["open"] and nxt["close"] < nxt["open"] and (nxt["high"]-nxt["low"]) >= .75*atr:
            bear_ob = (x["low"], x["high"])
        if j >= 2:
            if bars[j]["low"] > bars[j-2]["high"]:
                zone = (bars[j-2]["high"], bars[j]["low"])
                bull_fvg = zone[0]-tolerance <= b["close"] <= zone[1]+tolerance
            if bars[j]["high"] < bars[j-2]["low"]:
                zone = (bars[j]["high"], bars[j-2]["low"])
                bear_fvg = zone[0]-tolerance <= b["close"] <= zone[1]+tolerance
        if bull_ob and bear_ob and bull_fvg and bear_fvg:
            break

    # Golden retracement band from the most recent confirmed impulse leg.
    swing_low, swing_high = sl2, sh2
    impulse = max(1e-9, swing_high-swing_low)
    fib_buy = swing_high - impulse*.85 <= b["close"] <= swing_high - impulse*.70
    fib_sell = swing_low + impulse*.70 <= b["close"] <= swing_low + impulse*.85

    day = datetime.fromtimestamp(b["timestamp"], timezone.utc).date()
    piv = _daily_pivots(bars[:-1], day)
    pivot_hits = [k for k,v in piv.items() if k != "source_day" and abs(b["close"]-v) <= tolerance]
    near_pivot = bool(pivot_hits)
    in_bull_ob = bool(bull_ob and bull_ob[0]-tolerance <= b["close"] <= bull_ob[1]+tolerance)
    in_bear_ob = bool(bear_ob and bear_ob[0]-tolerance <= b["close"] <= bear_ob[1]+tolerance)

    # Optional candle models: wick-only liquidity rejection (IFC proxy) and
    # engulfing at least four prior candle bodies (BCD proxy).
    prior4 = bars[-5:-1]
    bcd_bull = bool(prior4 and b["close"] > b["open"] and
                    b["close"] > max(x["open"] for x in prior4) and
                    b["open"] < min(x["close"] for x in prior4))
    bcd_bear = bool(prior4 and b["close"] < b["open"] and
                    b["close"] < min(x["open"] for x in prior4) and
                    b["open"] > max(x["close"] for x in prior4))
    ifc_bull = b["low"] < prior_low and b["close"] > prior_low and close_pos > .60
    ifc_bear = b["high"] > prior_high and b["close"] < prior_high and close_pos < .40

    buy_checks = {
        "structure": bullish_structure and b["close"] > e50,
        "liquidity_sweep": sweep_low or ifc_bull,
        "bos": bos_up,
        "order_block_or_fvg": in_bull_ob or bull_fvg,
        "fibonacci_70_85": fib_buy,
        "pivot_confluence": near_pivot and any(k in ("PP", "S1", "S2", "S3", "CS1", "CS2", "CS3", "CS4") for k in pivot_hits),
        "ltf_confirmation": bullish_confirm,
    }
    sell_checks = {
        "structure": bearish_structure and b["close"] < e50,
        "liquidity_sweep": sweep_high or ifc_bear,
        "bos": bos_down,
        "order_block_or_fvg": in_bear_ob or bear_fvg,
        "fibonacci_70_85": fib_sell,
        "pivot_confluence": near_pivot and any(k in ("PP", "R1", "R2", "R3", "CR1", "CR2", "CR3", "CR4") for k in pivot_hits),
        "ltf_confirmation": bearish_confirm,
    }
    buy_score = round(100*sum(bool(x) for x in buy_checks)/len(buy_checks))
    sell_score = round(100*sum(bool(x) for x in sell_checks)/len(sell_checks))
    side = None
    checks = {}
    score = max(buy_score, sell_score)
    if buy_score >= min_score and all(buy_checks.values()) and buy_score > sell_score:
        side, checks = "BUY", buy_checks
    elif sell_score >= min_score and all(sell_checks.values()) and sell_score > buy_score:
        side, checks = "SELL", sell_checks

    risk = 1.2*atr
    entry = b["close"]
    stop = entry-risk if side == "BUY" else entry+risk
    tp1 = entry+(2.0*risk if side == "BUY" else -2.0*risk)
    tp2 = entry+(2.5*risk if side == "BUY" else -2.5*risk)
    factors = {
        "model": "ADAMAS SMC + Classic Pivot + Camarilla",
        "structure": "صاعد" if bullish_structure else ("هابط" if bearish_structure else "غير مكتمل"),
        "bos": "صاعد" if bos_up else ("هابط" if bos_down else "لا يوجد"),
        "liquidity_sweep": "أسفل القيعان" if sweep_low else ("أعلى القمم" if sweep_high else "لا يوجد"),
        "order_block": "منطقة شراء" if in_bull_ob else ("منطقة بيع" if in_bear_ob else "غير متفاعل"),
        "bull_fvg": bull_fvg, "bear_fvg": bear_fvg,
        "fib_70_85_buy": fib_buy, "fib_70_85_sell": fib_sell,
        "pivot_levels_near_price": pivot_hits, "pivot_reference_day": piv.get("source_day"),
        "camarilla_levels": {k: round(v, 3) for k,v in piv.items() if k.startswith("C")},
        "buy_score": buy_score, "sell_score": sell_score,
        "buy_conditions": buy_checks, "sell_conditions": sell_checks,
        "atr": round(atr, 3), "body_ratio": round(body_ratio, 2),
        "bcd_bull_proxy": bcd_bull, "bcd_bear_proxy": bcd_bear,
        "ifc_bull_proxy": ifc_bull, "ifc_bear_proxy": ifc_bear,
        "score_note": "درجة توافق الشروط وليست احتمال ربح أو تدفقاً مؤسسياً مؤكداً",
    }
    if side is None:
        return {"side": None, "score": score, "price": b["close"], "atr": atr, "factors": factors,
                "candle_at": datetime.fromtimestamp(b["timestamp"], timezone.utc).isoformat()}
    return {"side": side, "entry": entry, "stop": stop, "tp1": tp1, "tp2": tp2,
            "score": score, "price": b["close"], "atr": atr, "factors": factors,
            "candle_at": datetime.fromtimestamp(b["timestamp"], timezone.utc).isoformat()}


def run_adamas_backtest(bars, min_score=78, cost_r=0.05):
    """Chronological 70/30 OOS audit; entries next bar open, conservative SL-first."""
    if len(bars) < 500:
        raise ValueError("تحتاج العينة إلى 500 شمعة M30 على الأقل")
    split = int(len(bars)*.70)
    trades = []
    condition_counts = {"BUY": {}, "SELL": {}}
    score_buckets = {f"{side}_{n}_of_7": 0 for side in ("BUY", "SELL") for n in (5, 6, 7)}
    evaluated = 0
    i = max(230, split)
    while i < len(bars)-1:
        result = analyze_adamas_pivot(bars[:i+1], min_score=min_score)
        if not result:
            i += 1
            continue
        evaluated += 1
        factors = result.get("factors", {})
        for direction in ("BUY", "SELL"):
            checks = factors.get(direction.lower() + "_conditions", {})
            if checks:
                for name, passed in checks.items():
                    condition_counts[direction][name] = condition_counts[direction].get(name, 0) + int(bool(passed))
                passed_count = sum(bool(v) for v in checks.values())
                if passed_count >= 5:
                    score_buckets[f"{direction}_{passed_count}_of_7"] = score_buckets.get(f"{direction}_{passed_count}_of_7", 0) + 1
        if not result.get("side"):
            i += 1
            continue
        side = result["side"]
        entry_i = i+1
        entry = bars[entry_i]["open"]
        risk = 1.2*result["atr"]
        stop = entry-risk if side == "BUY" else entry+risk
        tp1 = entry+(2*risk if side == "BUY" else -2*risk)
        tp2 = entry+(2.5*risk if side == "BUY" else -2.5*risk)
        hit1, net, outcome, exit_i = False, None, "TIME", min(len(bars)-1, entry_i+24)
        for j in range(entry_i, exit_i+1):
            x = bars[j]
            sl = x["low"] <= (entry if hit1 else stop) if side == "BUY" else x["high"] >= (entry if hit1 else stop)
            one = x["high"] >= tp1 if side == "BUY" else x["low"] <= tp1
            two = x["high"] >= tp2 if side == "BUY" else x["low"] <= tp2
            if sl:
                net, outcome, exit_i = ((1.0-cost_r, "BE", j) if hit1 else (-1.0-cost_r, "SL", j))
                break
            if two:
                net, outcome, exit_i, hit1 = 2.25-cost_r, "TP2", j, True
                break
            if one:
                hit1 = True
        if net is None:
            move = ((bars[exit_i]["close"]-entry)/risk if side == "BUY" else (entry-bars[exit_i]["close"])/risk)
            net = (1.0 + .5*move if hit1 else move)-cost_r
        trades.append({"side":side,"net_r":net,"outcome":outcome,"tp1_hit":hit1,
                       "entry_time":bars[entry_i]["timestamp"],"entry":entry,
                       "stop":stop,"tp1":tp1,"tp2":tp2,"exit_time":bars[exit_i]["timestamp"]})
        i = exit_i+1
    wins = sum(t["tp1_hit"] for t in trades)
    gross_win = sum(t["net_r"] for t in trades if t["net_r"] > 0)
    gross_loss = abs(sum(t["net_r"] for t in trades if t["net_r"] < 0))
    eq = peak = dd = 0.0
    for t in trades:
        eq += t["net_r"]; peak=max(peak,eq); dd=max(dd,peak-eq)
    return {"bars":len(bars),"split_index":split,"oos_trades":len(trades),
            "oos_candles_evaluated":evaluated,"condition_pass_counts":condition_counts,
            "score_buckets":score_buckets,
            "tp1_success":wins,"losses_before_tp1":sum(t["outcome"]=="SL" for t in trades),
            "net_r":sum(t["net_r"] for t in trades),
            "profit_factor":gross_win/gross_loss if gross_loss else (None if not gross_win else 99.0),
            "max_drawdown_r":dd,"buy":sum(t["side"]=="BUY" for t in trades),
            "sell":sum(t["side"]=="SELL" for t in trades),"trades":trades,
            "method":"M30 closed bars, 70/30 chronological split, next-bar-open entry, TP1=2R 50%, TP2=2.5R, SL-first, cost=0.05R"}
