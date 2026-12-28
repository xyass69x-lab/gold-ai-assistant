"""YASS Precision Engine research-only strategy.

H1 trend + M30 BOS/retest + momentum confirmation.
No Fibonacci, no manipulation/sweep logic, no future-bar lookahead.
This module is used only by /precision_test and does not feed the live signal engine.
"""
from __future__ import annotations

from datetime import datetime, timezone
from math import isfinite

from app.market_engine import fetch_candles, TIMEFRAME_SECONDS, _ema, _atr

DEFAULTS = {
    "trend_fast": 20,
    "trend_slow": 50,
    "structure_lookback": 20,
    "retest_window": 6,
    "retest_atr_tolerance": 0.15,
    "momentum_body_atr": 0.35,
    "stop_atr_buffer": 0.20,
    "tp1_r": 1.0,
    "tp2_r": 2.0,
    "horizon": 24,
    "cost_r": 0.10,
    "max_trades_per_day": 2,
}


def _valid(b):
    try:
        o, h, l, c = (float(b[k]) for k in ("open", "high", "low", "close"))
        return all(isfinite(x) and x > 0 for x in (o, h, l, c)) and h >= max(o, c, l) and l <= min(o, c, h)
    except (KeyError, TypeError, ValueError):
        return False


def _h1_bias(bars, i, cfg):
    # Form H1 bars only from two fully closed M30 bars available at index i.
    h1 = []
    j = 1
    while j <= i:
        a, b = bars[j - 1], bars[j]
        if int(a["timestamp"]) % 3600 == 0 and int(b["timestamp"]) == int(a["timestamp"]) + 1800:
            h1.append({
                "timestamp": a["timestamp"], "open": a["open"],
                "high": max(a["high"], b["high"]), "low": min(a["low"], b["low"]),
                "close": b["close"],
            })
            j += 2
        else:
            j += 1
    if len(h1) < cfg["trend_slow"] + 2:
        return None
    closes = [x["close"] for x in h1]
    fast, slow = _ema(closes, cfg["trend_fast"]), _ema(closes, cfg["trend_slow"])
    if fast[-1] is None or slow[-1] is None or fast[-2] is None:
        return None
    if closes[-1] > slow[-1] and fast[-1] > slow[-1] and fast[-1] > fast[-2]:
        return "BUY"
    if closes[-1] < slow[-1] and fast[-1] < slow[-1] and fast[-1] < fast[-2]:
        return "SELL"
    return None


def _setup(bars, i, cfg):
    if i < max(220, cfg["structure_lookback"] + cfg["retest_window"] + 5):
        return None
    atrs = _atr(bars[:i + 1], 14)
    atr = atrs[-1]
    if not atr or atr <= 0:
        return None
    bias = _h1_bias(bars, i, cfg)
    if bias is None:
        return None

    # Find the most recent BOS, then require a later retest and a fresh
    # directional confirmation candle. Every reference ends at or before i.
    first = max(cfg["structure_lookback"] + 1, i - cfg["retest_window"] - 3)
    for bos_i in range(i - 2, first - 1, -1):
        prior = bars[bos_i - cfg["structure_lookback"]:bos_i]
        if len(prior) != cfg["structure_lookback"]:
            continue
        level_hi = max(x["high"] for x in prior)
        level_lo = min(x["low"] for x in prior)
        bos = bars[bos_i]
        side = "BUY" if bias == "BUY" and bos["close"] > level_hi else (
            "SELL" if bias == "SELL" and bos["close"] < level_lo else None
        )
        if side is None:
            continue
        retest_i = None
        for k in range(bos_i + 1, min(i, bos_i + cfg["retest_window"]) + 1):
            bar = bars[k]
            if side == "BUY":
                if bar["low"] <= level_hi + cfg["retest_atr_tolerance"] * atr and bar["close"] >= level_hi:
                    retest_i = k
                    break
            else:
                if bar["high"] >= level_lo - cfg["retest_atr_tolerance"] * atr and bar["close"] <= level_lo:
                    retest_i = k
                    break
        if retest_i is None or retest_i >= i:
            continue

        cur, prev = bars[i], bars[i - 1]
        body = abs(cur["close"] - cur["open"])
        if side == "BUY":
            confirmed = (cur["close"] > cur["open"] and cur["close"] > prev["high"]
                         and body >= cfg["momentum_body_atr"] * atr)
            stop = min(bars[retest_i]["low"], cur["low"]) - cfg["stop_atr_buffer"] * atr
            risk = cur["close"] - stop
        else:
            confirmed = (cur["close"] < cur["open"] and cur["close"] < prev["low"]
                         and body >= cfg["momentum_body_atr"] * atr)
            stop = max(bars[retest_i]["high"], cur["high"]) + cfg["stop_atr_buffer"] * atr
            risk = stop - cur["close"]
        if not confirmed or risk <= 0 or risk > 3.0 * atr:
            continue
        return {"side": side, "entry": cur["close"], "stop": stop, "risk": risk,
                "bos_index": bos_i, "retest_index": retest_i, "signal_index": i}
    return None


def _simulate(bars, entry_i, signal, cfg, end_i):
    side, entry, risk = signal["side"], bars[entry_i]["open"], signal["risk"]
    stop = entry - risk if side == "BUY" else entry + risk
    tp1 = entry + cfg["tp1_r"] * risk if side == "BUY" else entry - cfg["tp1_r"] * risk
    tp2 = entry + cfg["tp2_r"] * risk if side == "BUY" else entry - cfg["tp2_r"] * risk
    tp1_hit = False
    last = min(end_i - 1, entry_i + cfg["horizon"])
    for j in range(entry_i, last + 1):
        b = bars[j]
        stop_hit = b["low"] <= (entry if tp1_hit else stop) if side == "BUY" else b["high"] >= (entry if tp1_hit else stop)
        one = b["high"] >= tp1 if side == "BUY" else b["low"] <= tp1
        two = b["high"] >= tp2 if side == "BUY" else b["low"] <= tp2
        # Conservative OHLC assumption: active stop is considered first.
        if stop_hit:
            gross = 0.5 if tp1_hit else -1.0
            return {"r": gross - cfg["cost_r"], "tp1": tp1_hit, "tp2": False, "exit": j, "side": side}
        if two:
            return {"r": 0.5 * cfg["tp1_r"] + 0.5 * cfg["tp2_r"] - cfg["cost_r"],
                    "tp1": True, "tp2": True, "exit": j, "side": side}
        if one:
            tp1_hit = True
    close = bars[last]["close"]
    move = (close - entry) / risk if side == "BUY" else (entry - close) / risk
    gross = 0.5 * cfg["tp1_r"] + 0.5 * move if tp1_hit else move
    return {"r": gross - cfg["cost_r"], "tp1": tp1_hit, "tp2": False, "exit": last, "side": side}


def _stats(trades, bars):
    wins = sum(max(0.0, t["r"]) for t in trades)
    losses = abs(sum(min(0.0, t["r"]) for t in trades))
    eq = peak = dd = 0.0
    for t in trades:
        eq += t["r"]
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return {
        "trades": len(trades), "tp1": sum(t["tp1"] for t in trades),
        "tp2": sum(t["tp2"] for t in trades), "net_r": sum(t["r"] for t in trades),
        "pf": wins / losses if losses else (None if not wins else 99.0),
        "dd": dd, "buy": sum(t["side"] == "BUY" for t in trades),
        "sell": sum(t["side"] == "SELL" for t in trades),
        "bars": bars,
    }


def _run(bars, start, end, cfg):
    trades, daily = [], {}
    i = max(start, 220)
    while i < end - cfg["horizon"] - 1:
        signal = _setup(bars, i, cfg)
        if not signal:
            i += 1
            continue
        day = datetime.fromtimestamp(bars[i]["timestamp"], timezone.utc).date().isoformat()
        if daily.get(day, 0) >= cfg["max_trades_per_day"]:
            i += 1
            continue
        entry_i = i + 1
        trade = _simulate(bars, entry_i, signal, cfg, end)
        trades.append(trade)
        daily[day] = daily.get(day, 0) + 1
        i = trade["exit"] + 1
    return trades


def run_report():
    bars = [b for b in sorted(fetch_candles(), key=lambda x: x["timestamp"])
            if _valid(b) and b["timestamp"] + TIMEFRAME_SECONDS <= datetime.now(timezone.utc).timestamp()]
    if len(bars) < 800:
        return f"⚠️ العينة غير كافية: {len(bars)} شمعة M30 مغلقة؛ نحتاج 800 على الأقل."
    cfg = dict(DEFAULTS)
    split = int(len(bars) * 0.70)
    full = _run(bars, 220, len(bars), cfg)
    train = _run(bars, 220, split - cfg["horizon"], cfg)
    oos = _run(bars, split, len(bars), cfg)
    folds = []
    edges = [int(len(bars) * 0.40), int(len(bars) * 0.60), int(len(bars) * 0.80), len(bars)]
    for a, z in zip(edges[:-1], edges[1:]):
        folds.append(_stats(_run(bars, a, z, cfg), z - a))
    start = datetime.fromtimestamp(bars[0]["timestamp"], timezone.utc).strftime("%Y-%m-%d")
    finish = datetime.fromtimestamp(bars[-1]["timestamp"], timezone.utc).strftime("%Y-%m-%d")
    fmt = lambda label, s: (f"{label}: {s['trades']} صفقة | TP1 {s['tp1']} | TP2 {s['tp2']} | "
                            f"صافي {s['net_r']:+.2f}R | PF {s['pf'] if s['pf'] is not None else '—'} | "
                            f"DD {s['dd']:.2f}R | BUY {s['buy']} / SELL {s['sell']}")
    lines = [
        "🧪 YASS PRECISION ENGINE — RESEARCH ONLY",
        "XAU/USD M30 | H1 trend + BOS + retest + momentum confirmation",
        f"الفترة الفعلية: {start} إلى {finish} | {len(bars)} شمعة مغلقة",
        f"التقسيم الزمني: 70% تدريب / 30% اختبار مستقل | تكلفة مفترضة {cfg['cost_r']:.2f}R",
        "الحد الأقصى: صفقتان لكل يوم UTC | TP1 1R (50%) ثم التعادل | TP2 2R",
        "",
        fmt("كامل العينة", _stats(full, len(bars))),
        fmt("التدريب 70%", _stats(train, split)),
        fmt("خارج العينة 30%", _stats(oos, len(bars) - split)),
        "",
        "Walk-forward — قواعد ثابتة، دون ضبط على نتائج الفترات:",
    ]
    lines.extend(fmt(f"الفترة {n}", s) for n, s in enumerate(folds, 1))
    lines += [
        "",
        "قواعد الدخول: اتجاه H1 من EMA20/EMA50 وميل EMA20؛ BOS على M30؛ إعادة اختبار المستوى خلال 6 شموع؛ شمعة زخم مغلقة؛ الدخول بافتتاح الشمعة التالية.",
        "لا Fibonacci ولا منطق Manipulation/Sweep. لا ادعاء بتدفق أوامر مؤسسي.",
        "ملاحظة: مصدر البيانات الحالي Twelve Data يعيد حتى 5000 شمعة M30 في الاستدعاء؛ هذا الاختبار لا يضمن تغطية سنوات كاملة.",
        "التكلفة 0.10R افتراض بحثي وليست قياساً فعلياً للسبريد/الانزلاق/العمولة. افتراض OHLC محافظ عند لمس الوقف والهدف في الشمعة نفسها.",
        "بحث تاريخي فقط؛ لا يرسل إشارات ولا يغيّر محرك التداول الحي.",
    ]
    return "\n".join(lines)
