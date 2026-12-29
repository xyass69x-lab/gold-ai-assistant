"""Independent historical backtests for each YASS PRIME AI signal source.

Research-only: no live quote, Telegram sends, DB writes, or execution.
All candidates are evaluated on closed candles and entered at the next M5 open.
"""
from datetime import datetime, timezone
import math

from app.historical_data import fetch_historical_market_data, _fetch_timeframe
from app.strategy_mtf import analyze_mtf, atr
from app.scalp_strategy import analyze_scalp
from app.structure_strategy import analyze_structure
from app.gtc_structure import analyze_gtc_structure
from app.confluence_engine import analyze_confluence

HORIZON_BARS = 288
WARMUP_BARS = 250
TRAIN_FRACTION = 0.70
SCHOOL_NAMES = ("SMC", "AMD", "ICT", "TREND", "MOMENTUM", "MEAN_REVERSION")


def _metrics(trades):
    if not trades:
        return {"n": 0, "wins": 0, "losses": 0, "net": 0.0, "pf": None, "dd": 0.0}
    values = [float(t["r"]) for t in trades]
    gains = sum(x for x in values if x > 0)
    losses = -sum(x for x in values if x < 0)
    equity = peak = dd = 0.0
    for value in values:
        equity += value
        peak = max(peak, equity)
        dd = max(dd, peak - equity)
    return {
        "n": len(values), "wins": sum(x > 0 for x in values),
        "losses": sum(x < 0 for x in values), "net": sum(values),
        "pf": gains / losses if losses else None, "dd": dd,
    }


def _simulate(bars, entry_i, side, entry, stop, target):
    risk = abs(float(entry) - float(stop))
    if risk <= 0 or not all(math.isfinite(float(x)) for x in (entry, stop, target)):
        return None
    if (side == "BUY" and not stop < entry < target) or (side == "SELL" and not target < entry < stop):
        return None
    end = min(len(bars) - 1, entry_i + HORIZON_BARS)
    for j in range(entry_i, end + 1):
        bar = bars[j]
        stopped = bar["low"] <= stop if side == "BUY" else bar["high"] >= stop
        reached = bar["high"] >= target if side == "BUY" else bar["low"] <= target
        # Conservative OHLC assumption: stop wins if both levels touch in one candle.
        if stopped:
            return {"r": -1.0, "exit": j}
        if reached:
            return {"r": abs(target - entry) / risk, "exit": j}
    close = float(bars[end]["close"])
    direction = 1.0 if side == "BUY" else -1.0
    return {"r": (close - entry) * direction / risk, "exit": end}


def _format(label, trades, split):
    train = [t for t in trades if t["signal_i"] < split and t["exit"] < split]
    test = [t for t in trades if t["signal_i"] >= split]
    all_m, tr_m, te_m = _metrics(trades), _metrics(train), _metrics(test)

    def one(name, m):
        pf = f'{m["pf"]:.2f}' if m["pf"] is not None else "—"
        win = 100.0 * m["wins"] / m["n"] if m["n"] else 0.0
        return (f"{name}: {m['n']} صفقة | فوز {win:.1f}% | "
                f"صافي {m['net']:+.2f}R | PF {pf} | DD {m['dd']:.2f}R")
    return [f"【{label}】", one("التطوير 70%", tr_m),
            one("اختبار OOS 30%", te_m), one("كامل العينة", all_m)]


def _data_for_time(data, now):
    # Arrays may contain future bars; each analyzer receives a cutoff and must
    # use only bars whose close time is <= now.
    view = dict(data)
    view["checked_at"] = datetime.fromtimestamp(now, timezone.utc).isoformat()
    view["live_quote"] = None
    return view


def run_backtest_suite(data=None):
    if data is None:
        data = fetch_historical_market_data()
    data = dict(data)
    data.pop("live_quote", None)
    bars = data["m5"]
    if len(bars) < 1000:
        return (f"⚠️ لا يمكن إجراء مقارنة مستقلة موثوقة: عينة M5 فيها {len(bars)} شمعة فقط؛ "
                "نحتاج 1000 على الأقل، ويفضل 3000+ لتقسيم زمني.")
    # MTF needs long daily context. Other strategies can still be tested
    # independently if the daily provider is unavailable.
    daily_warning = None
    try:
        end_date = datetime.fromtimestamp(int(data["h1"][-1]["timestamp"]), timezone.utc).date()
        start_date = end_date.replace(year=end_date.year - 2)
        data["d1"] = _fetch_timeframe("D1", start_date, end_date, max_days=31)
        data["m1"] = []
        if len(data["d1"]) < 50:
            raise ValueError(f"Only {len(data['d1'])} D1 bars")
    except Exception as exc:
        data["d1"] = []
        data["m1"] = []
        daily_warning = f"MTF skipped: daily history unavailable ({type(exc).__name__})"
    split = int(len(bars) * TRAIN_FRACTION)
    names = ["MTF", "SCALP M5", "STRUCTURE M5", "GTC STRUCTURE"] + list(SCHOOL_NAMES)
    trades = {name: [] for name in names}
    next_free = {name: WARMUP_BARS for name in names}
    skipped = {name: 0 for name in names}

    for i in range(WARMUP_BARS, len(bars) - 1):
        next_bar = bars[i + 1]
        now = int(next_bar["timestamp"]) + 30
        entry = float(next_bar["open"])
        view = _data_for_time(data, now)
        # Synthetic quote is exactly the next candle open; no spread is modelled.
        view["live_quote"] = {"price": entry, "bid": entry, "ask": entry, "age_seconds": 0}

        candidates = {}
        snapshot = {}
        try:
            snapshot, signal = analyze_mtf(view, now)
            if signal:
                candidates["MTF"] = (signal["side"], signal["stop_loss"], signal["take_profit"])
        except (ValueError, KeyError, IndexError, TypeError):
            skipped["MTF"] += 1

        try:
            scalp = analyze_scalp(view, now, snapshot if "snapshot" in locals() else None)
            if scalp:
                candidates["SCALP M5"] = (scalp["side"], scalp["stop_loss"], scalp["take_profit"])
        except (ValueError, KeyError, IndexError, TypeError):
            skipped["SCALP M5"] += 1

        try:
            structure = analyze_structure(view, now, snapshot if "snapshot" in locals() else {})
            if structure:
                candidates["STRUCTURE M5"] = (structure["side"], structure["stop_loss"], structure["take_profit"])
        except (ValueError, KeyError, IndexError, TypeError):
            skipped["STRUCTURE M5"] += 1

        try:
            # GTC implementation excludes the last supplied bar, so supply data
            # through i+1: the final element is treated as the forming bar.
            gtc_view = dict(view)
            gtc_view["m5"] = bars[:i + 2]
            gtc_view["m15"] = [b for b in data["m15"] if int(b["timestamp"]) + 900 <= now] + [
                b for b in data["m15"] if int(b["timestamp"]) + 900 > now][:1]
            gtc = analyze_gtc_structure(gtc_view, now)
            if gtc:
                candidates["GTC STRUCTURE"] = (gtc["side"], gtc["stop_loss"], gtc["tp2"])
        except (ValueError, KeyError, IndexError, TypeError):
            skipped["GTC STRUCTURE"] += 1

        # Six-school engine: record each directional vote separately, not only
        # the combined 4-of-6 PRIME gate. Use the M15 candle direction as the
        # candidate side because the live confluence function requires it.
        closed15 = [b for b in data["m15"] if int(b["timestamp"]) + 900 <= now]
        if len(closed15) >= 205:
            school_side = "BUY" if closed15[-1]["close"] > closed15[-1]["open"] else "SELL"
            try:
                school_result = analyze_confluence(view, school_side, entry, require_confluence=False)
                votes = school_result.get("votes") or {}
                m15_atr = atr(closed15, 14)[-1]
                if m15_atr and m15_atr > 0:
                    risk = 1.5 * float(m15_atr)
                    stop = entry - risk if school_side == "BUY" else entry + risk
                    target = entry + 2.0 * risk if school_side == "BUY" else entry - 2.0 * risk
                    for school in SCHOOL_NAMES:
                        vote = votes.get(school)
                        if vote in ("BUY", "SELL"):
                            candidates[school] = (vote, stop if vote == school_side else
                                (entry + risk if vote == "SELL" else entry - risk),
                                target if vote == school_side else
                                (entry - 2.0 * risk if vote == "SELL" else entry + 2.0 * risk))
            except (ValueError, KeyError, IndexError, TypeError):
                for school in SCHOOL_NAMES:
                    skipped[school] += 1

        for name, (side, stop, target) in candidates.items():
            if i < next_free[name]:
                continue
            result = _simulate(bars, i + 1, side, entry, float(stop), float(target))
            if result is None:
                continue
            result.update({"signal_i": i, "side": side})
            trades[name].append(result)
            next_free[name] = result["exit"] + 1

    start = datetime.fromtimestamp(bars[0]["timestamp"], timezone.utc).strftime("%Y-%m-%d")
    end = datetime.fromtimestamp(bars[-1]["timestamp"], timezone.utc).strftime("%Y-%m-%d")
    lines = [
        "🧪 YASS PRIME AI — الاختبار المستقل للاستراتيجيات والمدارس",
        f"المصدر: {data.get('source', 'غير محدد')} | الفترة: {start} إلى {end}",
        f"M5={len(data['m5'])} | M15={len(data['m15'])} | H1={len(data['h1'])} | H4={len(data['h4'])} | D1={len(data['d1'])}",
        f"التقسيم الزمني: أول 70% تطوير حتى {datetime.fromtimestamp(bars[split]['timestamp'], timezone.utc).strftime('%Y-%m-%d')}، وآخر 30% اختبار OOS مستقل.",
        "كل استراتيجية تُحسب منفردة؛ الصفقة لا تُنسب إلى استراتيجية أخرى. الدخول افتتاح شمعة M5 التالية.",
        *([f"تنبيه بيانات: {daily_warning}"] if daily_warning else []),
        "المحاكاة: وقف الخسارة يُحتسب أولاً إذا لمس الوقف والهدف في الشمعة نفسها؛ لا سبريد أو انزلاق أو عمولة.",
        "المدارس الست تستخدم وقف 1.5×ATR(M15) وهدف 2R موحدين للمقارنة فقط؛ هذا ليس نظام أهدافها الحي.",
        "",
    ]
    for name in names:
        if name == "MTF" and daily_warning:
            lines.extend(["【MTF】", "لم يُختبر: بيانات D1 غير كافية/غير متاحة.", ""])
            continue
        lines.extend(_format(name, trades[name], split))
        lines.append(f"إشارات تعذر تقييمها/بيانات غير كافية: {skipped[name]}")
        lines.append("")
    lines += [
        "ملاحظة نطاق: HARMONIC ICT وPATTERN SCAN أدوات تشخيص/تأكيد في الكود الحالي وليستا مولدتي صفقة مستقلتين مع SL/TP؛ لذلك لا نختلق لهما نتائج ربح وخسارة.",
        "ملاحظة تنفيذ: لا يحاكي الاختبار السبريد أو الانزلاق أو فروق تسعير الوسيط. لا يُعد ضماناً للأداء المستقبلي.",
    ]
    return "\n".join(lines)
