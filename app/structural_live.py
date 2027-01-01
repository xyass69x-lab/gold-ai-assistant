"""Single live strategy: Structural Breakout Retest with fixed price distances."""
import json
from contextlib import closing
from datetime import datetime, timezone

from fastapi import BackgroundTasks, Request
from app import math_flow as core
from app.structural_signals import signals as _structural_signals

SL_DISTANCE = 12.0
TARGET_DISTANCES = (10.0, 15.0, 25.0)
MAX_HOLD_BARS = 24
STRATEGY_NAME = "STRUCTURAL BREAKOUT RETEST — FIXED POINTS"
_LAST_SIGNAL_CANDLE = None
_LAST_ANALYSIS_CANDLE = None


def _analysis_report(closed, current, sig):
    """Explain the adopted Structural Breakout Retest checklist for the latest closed M30 candle."""
    from app.quant_engine import atr
    bars = closed
    i = len(bars) - 1
    b, p = bars[i], bars[i - 1]
    av = atr(bars)[i]
    if av is None or av <= 0:
        return "⚠️ تعذر تقييم الشروط: ATR غير متاح."
    level_hi = max(x["high"] for x in bars[i - 21:i - 1])
    level_lo = min(x["low"] for x in bars[i - 21:i - 1])
    broke_up = p["close"] > level_hi
    broke_dn = p["close"] < level_lo
    buy_retest = b["low"] <= level_hi + .20 * av and b["close"] > level_hi and b["close"] > b["open"]
    sell_retest = b["high"] >= level_lo - .20 * av and b["close"] < level_lo and b["close"] < b["open"]
    buy_risk = max(1.2 * av, b["close"] - min(level_hi, b["low"]) + .10 * av)
    sell_risk = max(1.2 * av, max(level_lo, b["high"]) - b["close"] + .10 * av)
    buy_risk_ok = buy_risk <= 3.0 * av
    sell_risk_ok = sell_risk <= 3.0 * av
    if sig:
        side = sig["side"]
        checks = [
            ("اختراق المستوى السابق", broke_up if side == "BUY" else broke_dn),
            ("إعادة الاختبار والإغلاق في جهة الاختراق", buy_retest if side == "BUY" else sell_retest),
            ("مخاطرة النموذج ضمن الحد", buy_risk_ok if side == "BUY" else sell_risk_ok),
        ]
        status = "🟢 تأكيد دخول BUY" if side == "BUY" else "🔴 تأكيد دخول SELL"
    else:
        checks = [
            ("اختراق صاعد سابق", broke_up),
            ("اختراق هابط سابق", broke_dn),
            ("إعادة اختبار صاعدة مكتملة", buy_retest),
            ("إعادة اختبار هابطة مكتملة", sell_retest),
            ("مخاطرة نموذج الشراء ضمن الحد", buy_risk_ok),
            ("مخاطرة نموذج البيع ضمن الحد", sell_risk_ok),
        ]
        status = "⏳ لا يوجد تأكيد دخول مكتمل"
    lines = [f"📊 YASS PRIME AI — تحليل M30 الدوري",
             f"السعر الحالي: {_format_price(current['close'])}",
             f"الشمعة المغلقة: {datetime.fromtimestamp(b['timestamp'], timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
             status, "━━━━━━━━━━━━━━━━━━"]
    for label, ok in checks:
        lines.append(f"{'✅' if ok else '❌'} {label}")
    if not sig:
        missing = [label for label, ok in checks if not ok]
        lines += ["━━━━━━━━━━━━━━━━━━",
                  "السبب: " + ("لم تكتمل شروط الاختراق وإعادة الاختبار." if missing else "لا توجد إشارة صالحة في آخر شمعة."),
                  "المطلوب: " + ("؛ ".join(missing[:3]) if missing else "انتظار شمعة جديدة وتأكيد النموذج.")]
    else:
        lines += ["━━━━━━━━━━━━━━━━━━", "السبب: تحققت شروط استراتيجية Structural Breakout Retest على الشمعة المغلقة."]
    lines.append("هذا تحليل ومراقبة فقط؛ التنفيذ يدوي.")
    return "\n".join(lines)


def _db_init():
    with closing(core.db()) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS structural_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            signal_candle TEXT UNIQUE NOT NULL,
            entry_candle_ts INTEGER NOT NULL,
            side TEXT NOT NULL,
            entry REAL NOT NULL,
            stop REAL NOT NULL,
            tp1 REAL NOT NULL,
            tp2 REAL NOT NULL,
            tp3 REAL NOT NULL,
            tp1_hit INTEGER NOT NULL DEFAULT 0,
            tp2_hit INTEGER NOT NULL DEFAULT 0,
            tp3_hit INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'OPEN',
            last_checked_ts INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            closed_at TEXT
        )""")
        conn.commit()


def _fetch_live_bars():
    """Return 190+ closed M30 candles and the current candle; prefer Twelve Data, fall back to BiQuote."""
    errors = []
    if core.TWELVE_KEY:
        try:
            response = core.requests.get(core.API_URL, params={
                "symbol": "XAU/USD", "interval": "30min", "outputsize": 500,
                "timezone": "UTC", "apikey": core.TWELVE_KEY,
            }, timeout=20)
            if response.status_code == 429:
                raise RuntimeError("Twelve Data rate limit (429)")
            response.raise_for_status()
            payload = response.json()
            if payload.get("status") == "error" or "values" not in payload:
                raise RuntimeError("Twelve Data: " + str(payload.get("message", "بيانات غير متاحة"))[:160])
            now = int(core.time.time())
            rows = {}
            for item in payload["values"]:
                try:
                    o, h, lo, c = [float(item[k]) for k in ("open", "high", "low", "close")]
                    ts = core.parse_time(item["datetime"])
                    if min(o, h, lo, c) <= 0 or h < max(o, lo, c) or lo > min(o, h, c):
                        continue
                    rows[ts] = {"timestamp": ts, "open": o, "high": h, "low": lo, "close": c}
                except (KeyError, TypeError, ValueError):
                    continue
            ordered = [rows[k] for k in sorted(rows)]
            closed = [bar for bar in ordered if bar["timestamp"] + 1800 <= now]
            current = next((bar for bar in reversed(ordered) if bar["timestamp"] <= now < bar["timestamp"] + 1800), None)
            if len(closed) < 190:
                raise RuntimeError(f"Twelve Data M30 closed bars insufficient: {len(closed)}")
            if current is None:
                raise RuntimeError("Twelve Data M30 current candle unavailable")
            return closed, current
        except Exception as exc:
            errors.append(f"Twelve Data: {str(exc)[:140]}")
    else:
        errors.append("Twelve Data API key missing")

    try:
        from app.biquote_feed import fetch_closed_and_current
        closed, current = fetch_closed_and_current("30min")
        if len(closed) < 190:
            raise RuntimeError(f"BiQuote M30 closed bars insufficient: {len(closed)}")
        print(f"M30 LIVE DATA SOURCE: BiQuote fallback | closed_bars={len(closed)}", flush=True)
        return closed, current
    except Exception as exc:
        errors.append(f"BiQuote: {str(exc)[:140]}")
    raise RuntimeError("تعذر جلب بيانات M30 من المصدرين | " + " | ".join(errors))


def _trade_row():
    with closing(core.db()) as conn:
        row = conn.execute("""SELECT id, signal_candle, entry_candle_ts, side, entry, stop,
            tp1, tp2, tp3, tp1_hit, tp2_hit, tp3_hit, status
            FROM structural_trades WHERE status='OPEN' ORDER BY id DESC LIMIT 1""").fetchone()
    return row


def _format_price(x):
    return f"{x:.3f}"


def _alert_trade_open(trade):
    side = "شراء 🟢 BUY" if trade["side"] == "BUY" else "بيع 🔴 SELL"
    core.broadcast(
        f"🚨 {STRATEGY_NAME}\n━━━━━━━━━━━━━━━━━━\n"
        f"الأصل: XAU/USD | الإطار: M30\n"
        f"{'⚡ إشارة مبكرة أثناء تكوّن الشمعة\n' if trade.get('early') else '✅ تأكيد بعد إغلاق الشمعة\n'}"
        f"الاتجاه: {side}\n"
        f"الدخول: {_format_price(trade['entry'])}\n"
        f"وقف الخسارة: {_format_price(trade['stop'])} (12.00$)\n"
        f"TP1: {_format_price(trade['tp1'])} (10.00$) — ثلث الصفقة\n"
        f"TP2: {_format_price(trade['tp2'])} (15.00$) — ثلث الصفقة\n"
        f"TP3: {_format_price(trade['tp3'])} (25.00$) — ثلث الصفقة\n"
        "الوقف ثابت ولا يتحرك. التنفيذ يدوي؛ لا يرسل البوت أوامر للوسيط."
    )


def _monitor_open_trade(bars_to_check):
    row = _trade_row()
    if not row:
        return False
    (trade_id, signal_candle, entry_ts, side, entry, stop, tp1, tp2, tp3,
     hit1, hit2, hit3, status) = row
    hits = [bool(hit1), bool(hit2), bool(hit3)]
    for candle in bars_to_check:
        if candle["timestamp"] < entry_ts:
            continue
        stop_hit = candle["low"] <= stop if side == "BUY" else candle["high"] >= stop
        touched = [
            candle["high"] >= tp1 if side == "BUY" else candle["low"] <= tp1,
            candle["high"] >= tp2 if side == "BUY" else candle["low"] <= tp2,
            candle["high"] >= tp3 if side == "BUY" else candle["low"] <= tp3,
        ]
        # Conservative OHLC rule: stop takes priority when stop and a target are both touched.
        if stop_hit:
            with closing(core.db()) as conn:
                conn.execute("UPDATE structural_trades SET status='STOPPED', closed_at=?, last_checked_ts=? WHERE id=?",
                             (core.now_iso(), candle["timestamp"], trade_id))
                conn.commit()
            core.broadcast(
                f"🛑 STRUCTURAL — تم ضرب وقف الخسارة\n"
                f"الاتجاه: {side} | الدخول: {_format_price(entry)} | SL: {_format_price(stop)}\n"
                f"الأهداف المحققة سابقاً: " + (", ".join(f"TP{i+1}" for i, v in enumerate(hits) if v) or "لا يوجد") +
                "\nالوقف ثابت؛ راجع تنفيذك اليدوي."
            )
            return True
        newly_hit = []
        for i, yes in enumerate(touched):
            if yes and not hits[i]:
                hits[i] = True
                newly_hit.append(i)
        if newly_hit:
            with closing(core.db()) as conn:
                conn.execute("""UPDATE structural_trades SET tp1_hit=?, tp2_hit=?, tp3_hit=?,
                    last_checked_ts=? WHERE id=?""",
                    (int(hits[0]), int(hits[1]), int(hits[2]), candle["timestamp"], trade_id))
                conn.commit()
            for i in newly_hit:
                core.broadcast(
                    f"🎯 STRUCTURAL — تحقق TP{i+1}\n"
                    f"الاتجاه: {side} | الدخول: {_format_price(entry)}\n"
                    f"الهدف: {_format_price((tp1, tp2, tp3)[i])}\n"
                    "أغلق ثلث حجم الصفقة عند هذا الهدف. وقف الخسارة يبقى ثابتاً."
                )
        if all(hits):
            with closing(core.db()) as conn:
                conn.execute("UPDATE structural_trades SET status='TP3_DONE', closed_at=? WHERE id=?",
                             (core.now_iso(), trade_id))
                conn.commit()
            return True
        bars_held = max(0, (candle["timestamp"] - entry_ts) // 1800)
        if bars_held >= MAX_HOLD_BARS:
            with closing(core.db()) as conn:
                conn.execute("UPDATE structural_trades SET status='TIME_EXIT', closed_at=?, last_checked_ts=? WHERE id=?",
                             (core.now_iso(), candle["timestamp"], trade_id))
                conn.commit()
            remaining = 3 - sum(hits)
            core.broadcast(
                f"⏳ STRUCTURAL — انتهاء مدة الصفقة ({MAX_HOLD_BARS} شمعة M30)\n"
                f"الاتجاه: {side} | إغلاق الجزء المتبقي: {remaining}/3 عند إغلاق الشمعة {_format_price(candle['close'])}.\n"
                "تم إغلاق متابعة الصفقة؛ لا تحريك للوقف."
            )
            return True
    return True


def _intrabar_signal(closed, current):
    """Optional early M30 signal from the still-forming candle; regular closed-bar path remains intact."""
    from app.quant_engine import ema, atr
    bars = closed + [current]
    i = len(bars) - 1
    if i < 190 or i < 22:
        return None
    closes = [x["close"] for x in bars]
    e20, e50 = ema(closes, 20), ema(closes, 50)
    av = atr(bars)[i]
    if av is None or av <= 0 or e20[i] is None or e50[i] is None:
        return None
    b, p = bars[i], bars[i - 1]
    level_hi = max(x["high"] for x in bars[i - 21:i - 1])
    level_lo = min(x["low"] for x in bars[i - 21:i - 1])
    if p["close"] > level_hi and b["low"] <= level_hi + .20 * av and b["close"] > level_hi and b["close"] > b["open"]:
        risk = max(1.2 * av, b["close"] - min(level_hi, b["low"]) + .10 * av)
        if risk <= 3.0 * av:
            return {"side": "BUY", "risk": risk, "price": b["close"], "atr": av}
    if p["close"] < level_lo and b["high"] >= level_lo - .20 * av and b["close"] < level_lo and b["close"] < b["open"]:
        risk = max(1.2 * av, max(level_lo, b["high"]) - b["close"] + .10 * av)
        if risk <= 3.0 * av:
            return {"side": "SELL", "risk": risk, "price": b["close"], "atr": av}
    return None


def evaluate_structural_once():
    global _LAST_SIGNAL_CANDLE, _LAST_ANALYSIS_CANDLE
    closed, current = _fetch_live_bars()

    # Include the forming candle as the next bar so the final closed candle
    # is evaluated exactly like the backtest's signal candle (entry next open).
    signals = _structural_signals(closed + [current])
    sig = signals[-2]
    intrabar_sig = _intrabar_signal(closed, current)
    candle = closed[-1]
    candle_key = datetime.fromtimestamp(candle["timestamp"], timezone.utc).isoformat()

    # Manage any existing trade, while still sending one explanation per newly
    # closed M30 candle so the Telegram bot never appears silent.
    open_trade = _trade_row()
    if open_trade:
        _monitor_open_trade(closed + [current])
        if candle_key != _LAST_ANALYSIS_CANDLE:
            core.broadcast("📊 YASS PRIME AI — تحديث متابعة الصفقة\\n"
                           f"الصفقة المفتوحة: {open_trade[3]} | الدخول: {_format_price(open_trade[4])}\\n"
                           f"السعر الحالي: {_format_price(current['close'])}\\n"
                           "لا يتم فتح صفقة جديدة أثناء وجود الصفقة الحالية. متابعة الوقف والأهداف مستمرة.")
            _LAST_ANALYSIS_CANDLE = candle_key
        core.STATE.update({"status": "running", "message": "Structural Breakout Retest: متابعة الصفقة المفتوحة",
                           "last_check": core.now_iso(), "last_candle": candle_key,
                           "price": current["close"], "score": None, "factors": {}})
        return None

    if candle_key != _LAST_ANALYSIS_CANDLE:
        core.broadcast(_analysis_report(closed, current, sig))
        _LAST_ANALYSIS_CANDLE = candle_key
    core.STATE.update({"status": "running", "message": "Structural Breakout Retest يعمل على M30",
                       "last_check": core.now_iso(), "last_candle": candle_key,
                       "price": current["close"], "score": None, "factors": {}})
    # Preserve the original confirmed M30 close signal and its next-candle-open entry.
    if sig and candle_key != _LAST_SIGNAL_CANDLE:
        _LAST_SIGNAL_CANDLE = candle_key
        side = sig["side"]
        entry = float(current["open"])
        signal_key = candle_key
        early = False
    elif intrabar_sig:
        # Optional early path: trigger as soon as the forming M30 candle meets the same
        # breakout/retest/risk checks. Entry is the observed live price, not candle open.
        signal_key = datetime.fromtimestamp(current["timestamp"], timezone.utc).isoformat()
        if signal_key == _LAST_SIGNAL_CANDLE:
            return None
        _LAST_SIGNAL_CANDLE = signal_key
        side = intrabar_sig["side"]
        entry = float(current["close"])
        early = True
    else:
        return None

    stop = entry - SL_DISTANCE if side == "BUY" else entry + SL_DISTANCE
    targets = ([entry + x for x in TARGET_DISTANCES] if side == "BUY"
               else [entry - x for x in TARGET_DISTANCES])
    # M30 OHLC cannot separate pre-entry and post-entry extremes inside the same candle.
    # For an early entry, begin OHLC trade monitoring from the next full M30 candle.
    monitor_start_ts = current["timestamp"] + 1800 if early else current["timestamp"]
    trade = {"signal_candle": signal_key, "entry_candle_ts": monitor_start_ts, "side": side,
             "entry": entry, "stop": stop, "tp1": targets[0], "tp2": targets[1], "tp3": targets[2],
             "early": early}
    with closing(core.db()) as conn:
        cur = conn.execute("""INSERT OR IGNORE INTO structural_trades
            (signal_candle, entry_candle_ts, side, entry, stop, tp1, tp2, tp3, created_at)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (signal_key, current["timestamp"], side, entry, stop, *targets, core.now_iso()))
        conn.commit()
        inserted = cur.rowcount == 1
    if inserted:
        _alert_trade_open(trade)
        core.STATE["message"] = ("تم إصدار إشارة مبكرة داخل شمعة M30" if early else
                                 "تم إصدار إشارة Structural مؤكدة بعد إغلاق M30")
        return trade
    return None


def _fetch_backtest_year_bars(year=2026):
    """Fetch M30 historical bars from AlgoSpecial for backtesting only.

    The free preview is limited to 31 days and 2,000 rows per request.
    Requests are chunked to 30 days. Provider timestamps are broker-server time;
    they are treated as a consistent timeline because this strategy has no
    time-of-day/session filter. This function is not used by the live engine.
    """
    from datetime import timedelta
    import requests

    start = datetime(year - 1, 12, 1, tzinfo=timezone.utc)
    # The published XAUUSD catalogue currently ends on 2026-10-30.
    # Report a partial-year sample honestly rather than imply full-year coverage.
    provider_end = datetime(2026, 10, 31, tzinfo=timezone.utc)
    finish = min(datetime(year + 1, 1, 1, tzinfo=timezone.utc), provider_end)
    if finish <= datetime(year, 1, 1, tzinfo=timezone.utc):
        raise RuntimeError("AlgoSpecial لا يحتوي بيانات ضمن سنة الاختبار المطلوبة")
    url = "https://www.algospecial.com/api/ohlc.php"
    bars = {}
    cursor = start
    chunk_number = 0
    total_chunks = (finish - start).days // 30 + (1 if (finish - start).days % 30 else 0)
    while cursor < finish:
        chunk_number += 1
        end = min(cursor + timedelta(days=30), finish)
        print(f"M30 BACKTEST: requesting AlgoSpecial chunk {chunk_number}/{total_chunks} ({cursor.date()} to {(end - timedelta(days=1)).date()})", flush=True)
        params = {
            "symbol": "XAUUSD", "tf": "M30",
            "from": cursor.strftime("%Y-%m-%d"),
            "to": (end - timedelta(seconds=1)).strftime("%Y-%m-%d"),
            "format": "json",
        }
        response = requests.get(url, params=params, timeout=45)
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After", "60")
            raise RuntimeError(f"AlgoSpecial rate limit (429); retry after {retry_after}s")
        response.raise_for_status()
        payload = response.json()
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise RuntimeError("AlgoSpecial: استجابة OHLC غير صالحة أو لا تحتوي data")
        for item in rows:
            try:
                raw_ts = str(item["Timestamp"])
                ts_dt = datetime.strptime(raw_ts, "%Y.%m.%d %H:%M:%S").replace(tzinfo=timezone.utc)
                ts = int(ts_dt.timestamp())
                op, hi, lo, cl = [float(item[k]) for k in ("Open", "High", "Low", "Close")]
                if min(op, hi, lo, cl) <= 0 or hi < max(op, lo, cl) or lo > min(op, hi, cl):
                    continue
                if start.timestamp() <= ts < finish.timestamp():
                    bars[ts] = {"timestamp": ts, "open": op, "high": hi, "low": lo, "close": cl}
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
        cursor = end
        print(f"M30 BACKTEST: chunk {chunk_number}/{total_chunks} received {len(rows)} rows; {len(bars)} unique valid bars so far", flush=True)
        core.time.sleep(1)

    ordered = [bars[k] for k in sorted(bars)]
    if len(ordered) < 3000:
        raise RuntimeError(f"AlgoSpecial M30 history insufficient: {len(ordered)} valid bars")
    gaps = sum(1 for left, right in zip(ordered, ordered[1:]) if right["timestamp"] - left["timestamp"] > 5400)
    print(f"M30 BACKTEST DATA SOURCE: AlgoSpecial | {len(ordered)} bars | {datetime.fromtimestamp(ordered[0]['timestamp'], timezone.utc).date()} to {datetime.fromtimestamp(ordered[-1]['timestamp'], timezone.utc).date()} | large gaps={gaps} | historical only")
    return ordered

def _fetch_m5_backtest_bars(year=2026):
    """Fetch M5 history with fewer, slower requests and patient 429 recovery."""
    if not core.TWELVE_KEY:
        raise RuntimeError("TWELVE_DATA_API_KEY غير مضبوط في Render")
    from datetime import timedelta
    start = datetime(year - 1, 12, 1, tzinfo=timezone.utc)
    finish = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    bars = {}
    cursor = start
    # 17 days is below Twelve Data's 5,000-bar response ceiling for M5
    # calendar data and reduces the number of API calls versus 12-day chunks.
    while cursor < finish:
        end = min(cursor + timedelta(days=17), finish)
        params = {"symbol": "XAU/USD", "interval": "5min", "outputsize": 5000,
                  "timezone": "UTC", "order": "ASC",
                  "start_date": cursor.strftime("%Y-%m-%d %H:%M:%S"),
                  "end_date": end.strftime("%Y-%m-%d %H:%M:%S"),
                  "apikey": core.TWELVE_KEY}
        response = None
        for attempt in range(6):
            response = core.requests.get(core.API_URL, params=params, timeout=60)
            if response.status_code != 429:
                break
            if attempt == 5:
                raise RuntimeError(
                    "Twelve Data ما زال يفرض حد الطلبات على بيانات M5 بعد 6 محاولات. "
                    "انتظر فترة أطول قبل إعادة الاختبار؛ لم تتغير إعدادات الاستراتيجية."
                )
            retry_after = response.headers.get("Retry-After", "")
            try:
                wait_seconds = max(60, min(900, int(float(retry_after))))
            except (TypeError, ValueError):
                wait_seconds = min(900, 60 * (2 ** attempt))
            core.time.sleep(wait_seconds)
        response.raise_for_status()
        payload = response.json()
        if payload.get("status") == "error" or "values" not in payload:
            raise RuntimeError("Twelve Data: " + str(payload.get("message", "بيانات M5 غير متاحة"))[:160])
        for item in payload["values"]:
            try:
                ts = core.parse_time(item["datetime"])
                op, hi, lo, cl = [float(item[k]) for k in ("open", "high", "low", "close")]
                if min(op, hi, lo, cl) > 0 and hi >= max(op, lo, cl) and lo <= min(op, hi, cl):
                    if start.timestamp() <= ts < finish.timestamp():
                        bars[ts] = {"timestamp": ts, "open": op, "high": hi, "low": lo, "close": cl}
            except (KeyError, TypeError, ValueError):
                continue
        cursor = end
        if cursor < finish:
            # Keep the request rate gentle to avoid triggering the provider throttle.
            core.time.sleep(15)
    ordered = [bars[k] for k in sorted(bars)]
    if len(ordered) < 20000:
        raise RuntimeError(f"بيانات M5 غير مكتملة: تم استلام {len(ordered)} شمعة فقط")
    return ordered


def _m5_setup_signals(bars):
    """M5 structural retest entries gated by aligned M30 and M5 EMA20/EMA50."""
    from app.quant_engine import ema
    m30 = {}
    for b in bars:
        bucket = (b["timestamp"] // 1800) * 1800
        if bucket not in m30:
            m30[bucket] = {"timestamp": bucket, "open": b["open"], "high": b["high"],
                           "low": b["low"], "close": b["close"]}
        else:
            m30[bucket]["high"] = max(m30[bucket]["high"], b["high"])
            m30[bucket]["low"] = min(m30[bucket]["low"], b["low"])
            m30[bucket]["close"] = b["close"]
    m30_bars = [m30[k] for k in sorted(m30)]
    closes = [b["close"] for b in m30_bars]
    e20, e50 = ema(closes, 20), ema(closes, 50)
    # Stronger backtest-only confirmation: M5 EMA20/EMA50 must also agree
    # with the M30 trend before a structural retest is accepted.
    m5_closes = [b["close"] for b in bars]
    m5_e20, m5_e50 = ema(m5_closes, 20), ema(m5_closes, 50)
    m30_index = {b["timestamp"]: i for i, b in enumerate(m30_bars)}
    raw = _structural_signals(bars)
    out = [None] * len(bars)
    for i in range(len(bars) - 1):
        if not raw[i]:
            continue
        signal_close = bars[i]["timestamp"] + 300
        bucket = (signal_close // 1800) * 1800 - 1800
        mi = m30_index.get(bucket)
        if mi is None or e20[mi] is None or e50[mi] is None:
            continue
        side = raw[i]["side"]
        if m5_e20[i] is None or m5_e50[i] is None:
            continue
        m30_aligned = ((side == "BUY" and e20[mi] > e50[mi]) or
                       (side == "SELL" and e20[mi] < e50[mi]))
        m5_aligned = ((side == "BUY" and m5_e20[i] > m5_e50[i]) or
                      (side == "SELL" and m5_e20[i] < m5_e50[i]))
        if m30_aligned and m5_aligned:
            out[i] = raw[i]
    return out


def run_m5_backtest_job(chat_id):
    """Isolated M5 setup: three equal portions, $6/$9/$12 targets, fixed $12 stop, 24 M5 bars max."""
    try:
        bars = _fetch_m5_backtest_bars(2026)
        detected = _m5_setup_signals(bars)
        trades = []
        next_available = 0
        year_start_ts = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
        target_distances = (6.0, 9.0, 12.0)
        for i in range(len(bars) - 1):
            if bars[i]["timestamp"] < year_start_ts or i < next_available or not detected[i]:
                continue
            side = detected[i]["side"]
            entry_i = i + 1
            entry = bars[entry_i]["open"]
            stop = entry - 12.0 if side == "BUY" else entry + 12.0
            targets = ([entry + d for d in target_distances] if side == "BUY"
                       else [entry - d for d in target_distances])
            hit = [False, False, False]
            exit_reason, exit_i = "TIME", min(entry_i + 23, len(bars) - 1)
            pnl = 0.0
            for j in range(entry_i, exit_i + 1):
                b = bars[j]
                stop_hit = b["low"] <= stop if side == "BUY" else b["high"] >= stop
                touched = [
                    b["high"] >= targets[k] if side == "BUY" else b["low"] <= targets[k]
                    for k in range(3)
                ]
                # Conservative OHLC rule: if stop and any target are touched in
                # the same candle, count the stop first; only prior targets remain.
                if stop_hit:
                    pnl += sum(target_distances[k] / 3.0 for k in range(3) if hit[k])
                    pnl -= sum(1 for k in range(3) if not hit[k]) * 12.0 / 3.0
                    exit_reason, exit_i = "SL", j
                    break
                for k in range(3):
                    if touched[k] and not hit[k]:
                        hit[k] = True
                        pnl += target_distances[k] / 3.0
                if all(hit):
                    exit_reason, exit_i = "TP3", j
                    break
            if exit_reason == "TIME":
                move = bars[exit_i]["close"] - entry
                direction = 1.0 if side == "BUY" else -1.0
                for k in range(3):
                    if not hit[k]:
                        pnl += direction * move / 3.0
            trades.append({"side": side, "pnl": pnl, "outcome": exit_reason, "hits": hit})
            next_available = exit_i + 1
        if not trades:
            core.send(chat_id, "🧪 اختبار M5 لعام 2026 انتهى: لم تظهر صفقات وفق الشروط.")
            return
        net = sum(t["pnl"] for t in trades)
        gp = sum(t["pnl"] for t in trades if t["pnl"] > 0)
        gl = -sum(t["pnl"] for t in trades if t["pnl"] < 0)
        equity = peak = max_dd = 0.0
        for t in trades:
            equity += t["pnl"]
            peak = max(peak, equity)
            max_dd = max(max_dd, peak - equity)
        buys = sum(t["side"] == "BUY" for t in trades)
        tp_counts = [sum(t["hits"][k] for t in trades) for k in range(3)]
        sl = sum(t["outcome"] == "SL" for t in trades)
        timed_trades = [t for t in trades if t["outcome"] == "TIME"]
        timed_positive = sum(t["pnl"] > 0 for t in timed_trades)
        timed_negative = sum(t["pnl"] < 0 for t in timed_trades)
        timed_flat = len(timed_trades) - timed_positive - timed_negative
        timed_net = sum(t["pnl"] for t in timed_trades)
        timed_avg = timed_net / len(timed_trades) if timed_trades else 0.0
        core.send(chat_id,
            "🧪 YASS PRIME AI — M5 BREAKOUT/RETEST SETUP\\n"
            "اختبار 2026 | XAU/USD | M5 مع فلتر اتجاه M30 (EMA20/EMA50)\\n"
            f"الشموع: {len(bars)} | الصفقات: {len(trades)}\\n"
            f"BUY: {buys} | SELL: {len(trades)-buys}\\n"
            f"TP1 (+6$): {tp_counts[0]} | TP2 (+9$): {tp_counts[1]} | TP3 (+12$): {tp_counts[2]} | SL (-12$): {sl} | خروج زمني: {len(timed_trades)}\\n"
            f"تفصيل TIME: رابحة {timed_positive} | خاسرة {timed_negative} | تعادل {timed_flat}\\n"
            f"صافي TIME: {timed_net:+.2f}$ | متوسط TIME: {timed_avg:+.2f}$\\n"
            f"Net: {net:+.2f}$ | PF: {(gp/gl if gl else (99.0 if gp else 0.0)):.2f}\\n"
            f"Max DD: {max_dd:.2f}$ | متوسط الصفقة: {net/len(trades):+.2f}$\\n"
            "القواعد: إشارة Structural Retest على M5 مع اتجاه M30، دخول افتتاح الشمعة التالية، "
            "تقسيم الصفقة إلى ثلاثة أجزاء متساوية: TP1 +6$ وTP2 +9$ وTP3 +12$، وقف ثابت -12$، "
            "حد أقصى 24 شمعة M5 (ساعتان). إذا لمس الوقف وأي هدف في الشمعة نفسها يُحسب الوقف أولاً. "
            "دون سبريد أو انزلاق أو عمولة."
        )
    except Exception as exc:
        core.send(chat_id, f"❌ تعذر إكمال اختبار M5: {str(exc)[:220]}")

def run_structural_backtest_job(chat_id):
    """One-year 2026 out-of-sample expanded breakout + retest backtest; live strategy unchanged."""
    started_at = core.time.time()
    print("M30 BACKTEST: task started; source=AlgoSpecial; year=2026", flush=True)
    core.STATE["struct_backtest"] = {"status": "running", "started_at": core.now_iso()}
    try:
        # Backtest-only target experiment: $8/$15/$25; live strategy remains unchanged.
        backtest_targets = (8.0, 15.0, 25.0)
        print("M30 BACKTEST: fetching historical bars", flush=True)
        bars = _fetch_backtest_year_bars(2026)
        print(f"M30 BACKTEST: data ready; bars={len(bars)}; detecting signals", flush=True)
        detected = _expanded_backtest_signals(bars)
        print(f"M30 BACKTEST: signal detection complete; signals={sum(1 for x in detected if x)}", flush=True)
        trades = []
        next_available = 0
        year_start_ts = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
        for i in range(len(bars) - 1):
            if bars[i]["timestamp"] < year_start_ts or i < next_available or not detected[i]:
                continue
            side = detected[i]["side"]
            entry_i = i + 1
            entry = bars[entry_i]["open"]
            stop = entry - SL_DISTANCE if side == "BUY" else entry + SL_DISTANCE
            targets = ([entry + d for d in backtest_targets] if side == "BUY"
                       else [entry - d for d in backtest_targets])
            hit = [False, False, False]
            exit_reason = "TIME"
            exit_i = min(entry_i + MAX_HOLD_BARS - 1, len(bars) - 1)
            pnl = 0.0
            for j in range(entry_i, exit_i + 1):
                bar = bars[j]
                stop_hit = bar["low"] <= stop if side == "BUY" else bar["high"] >= stop
                if stop_hit:
                    pnl += sum((backtest_targets[k] if hit[k] else 0.0) for k in range(3)) / 3.0
                    pnl -= sum(1 for k in range(3) if not hit[k]) * SL_DISTANCE / 3.0
                    exit_reason = "SL"
                    exit_i = j
                    break
                for k, target in enumerate(targets):
                    touched = bar["high"] >= target if side == "BUY" else bar["low"] <= target
                    if touched and not hit[k]:
                        hit[k] = True
                        pnl += backtest_targets[k] / 3.0
                if all(hit):
                    exit_reason = "TP3"
                    exit_i = j
                    break
            if exit_reason == "TIME":
                close = bars[exit_i]["close"]
                direction = 1.0 if side == "BUY" else -1.0
                for k in range(3):
                    if not hit[k]:
                        pnl += direction * (close - entry) / 3.0
            trades.append({"side": side, "pnl": pnl, "hits": hit, "exit": exit_reason})
            next_available = exit_i + 1

        if not trades:
            core.send(chat_id, "🧪 اختبار خارج العينة 2026 انتهى: لم تظهر أي صفقة وفق شروط الاستراتيجية.")
            return
        net = sum(t["pnl"] for t in trades)
        gross_profit = sum(t["pnl"] for t in trades if t["pnl"] > 0)
        gross_loss = -sum(t["pnl"] for t in trades if t["pnl"] < 0)
        equity = peak = max_dd = 0.0
        for t in trades:
            equity += t["pnl"]
            peak = max(peak, equity)
            max_dd = max(max_dd, peak - equity)
        buys = sum(t["side"] == "BUY" for t in trades)
        sells = len(trades) - buys
        tp_counts = [sum(t["hits"][k] for t in trades) for k in range(3)]
        # TP1 means the trade is classified as successful even if the
        # remaining portions later hit SL. Net PnL still reflects all portions.
        success_count = sum(t["hits"][0] for t in trades)
        sl_count = sum(t["exit"] == "SL" and not t["hits"][0] for t in trades)
        msg = (
            "🧪 YASS PRIME AI — STRUCTURAL BREAKOUT RETEST\n"
            "اختبار خارج العينة: 2026 | XAU/USD | M30\n"
            f"الشموع: {len(bars)} | الصفقات: {len(trades)}\n"
            f"BUY: {buys} | SELL: {sells}\n"
            f"TP1: {tp_counts[0]} | TP2: {tp_counts[1]} | TP3: {tp_counts[2]}\n"
            f"الناجحة (وصلت TP1): {success_count} | SL قبل TP1: {sl_count}\n"
            f"Net: {net:+.2f}$ | PF: {(gross_profit / gross_loss if gross_loss else 0):.2f}\n"
            f"Max DD: {max_dd:.2f}$ | متوسط الصفقة: {net / len(trades):+.2f}$\n"
            "القواعد: دخول افتتاح الشمعة التالية، 3 أجزاء متساوية، وقف ثابت 12$، "
            "أهداف 8$/15$/25$، أولوية الوقف عند تلامس الوقف والهدف في الشمعة نفسها، "
            "حد أقصى 24 شمعة. دون سبريد أو انزلاق أو عمولة."
        )
        core.send(chat_id, msg)
        elapsed = round(core.time.time() - started_at, 1)
        core.STATE["struct_backtest"] = {"status": "completed", "finished_at": core.now_iso(), "elapsed_seconds": elapsed, "bars": len(bars), "trades": len(trades)}
        print(f"M30 BACKTEST: completed in {elapsed}s; bars={len(bars)}; trades={len(trades)}", flush=True)
    except Exception as exc:
        core.STATE["struct_backtest"] = {"status": "failed", "finished_at": core.now_iso(), "error": str(exc)[:220]}
        print(f"M30 BACKTEST: failed: {type(exc).__name__}: {exc}", flush=True)
        core.send(chat_id, f"❌ تعذر إكمال اختبار خارج العينة 2026: {str(exc)[:220]}")

def _help(chat_id):
    core.send(chat_id,
        f"📊 {core.APP_NAME} — الاستراتيجية الحية الوحيدة\n"
        "Structural Breakout Retest | XAU/USD | M30\n"
        "/start ربط التنبيهات\n/status حالة المحرك\n/signal آخر إشارة محفوظة\n"
        "/results حالة آخر صفقة وأهدافها\n/structbacktest اختبار خارج العينة لسنة 2026\n/testalert اختبار وصول التنبيه\n"
        "SL 120 نقطة ($12) | TP1 100 ($10) | TP2 150 ($15) | TP3 250 ($25)\n"
        "ثلث الصفقة عند كل هدف؛ الوقف ثابت. التنفيذ يدوي ولا يرسل البوت أوامر للوسيط.")


async def structural_webhook(request: Request, background_tasks: BackgroundTasks):
    try:
        update = await request.json()
        message = update.get("message") or {}
        chat_id = str((message.get("chat") or {}).get("id", ""))
        text = str(message.get("text", "")).strip()
        command = text.split()[0].split("@")[0].lower() if text else ""
        if not chat_id:
            return {"ok": True}
        from app import asia_sniper
        if asia_sniper.handle_command(command, chat_id, background_tasks):
            return {"ok": True}
        if command == "/start":
            with closing(core.db()) as conn:
                conn.execute("INSERT OR REPLACE INTO chats(chat_id,active,created_at) VALUES(?,1,?)",
                             (chat_id, core.now_iso()))
                conn.commit()
            core.send(chat_id, "تم ربطك بتنبيهات Structural Breakout Retest. أرسل /help للأوامر.")
        elif command == "/help":
            _help(chat_id)
        elif command == "/status":
            core.send(chat_id, f"الحالة: {core.STATE.get('status')}\n{core.STATE.get('message')}\nآخر فحص: {core.STATE.get('last_check')}")
        elif command == "/signal":
            with closing(core.db()) as conn:
                row = conn.execute("""SELECT side,entry,stop,tp1,tp2,tp3,signal_candle
                    FROM structural_trades ORDER BY id DESC LIMIT 1""").fetchone()
            if row:
                side, entry, stop, tp1, tp2, tp3, stamp = row
                core.send(chat_id, f"آخر إشارة: {side} | Entry {entry:.3f} | SL {stop:.3f} | TP1 {tp1:.3f} | TP2 {tp2:.3f} | TP3 {tp3:.3f} | {stamp}")
            else:
                core.send(chat_id, "لا توجد إشارة Structural محفوظة حتى الآن.")
        elif command == "/results":
            row = _trade_row()
            if row:
                core.send(chat_id, f"الصفقة المفتوحة: {row[3]} | Entry {_format_price(row[4])} | SL {_format_price(row[5])}\nTP1 {_format_price(row[6])}: {'تم' if row[9] else 'بانتظار'}\nTP2 {_format_price(row[7])}: {'تم' if row[10] else 'بانتظار'}\nTP3 {_format_price(row[8])}: {'تم' if row[11] else 'بانتظار'}")
            else:
                core.send(chat_id, "لا توجد صفقة مفتوحة حالياً.")
        elif command == "/structbacktest":
            background_tasks.add_task(run_structural_backtest_job, chat_id)
            core.send(chat_id, "🧪 بدأ اختبار خارج العينة لسنة 2026 لاستراتيجية Structural Breakout Retest على بيانات XAU/USD M30. سأرسل النتائج عند اكتماله.")
        elif command == "/m5backtest":
            background_tasks.add_task(run_m5_backtest_job, chat_id)
            core.send(chat_id, "🧪 بدأ اختبار Setup M5 لعام 2026: هدف +8$، وقف -7$، ومدة قصوى 12 شمعة. الاستراتيجية الحية لم تتغير.")
        elif command == "/testalert":
            core.send(chat_id, f"🔔 اختبار التنبيه — {core.APP_NAME} / Structural Breakout Retest")
        else:
            core.send(chat_id, "الأمر غير معروف. أرسل /help.")
    except Exception as exc:
        try:
            core.STATE["webhook_error"] = str(exc)[:180]
        except Exception:
            pass
    return {"ok": True}


async def setup_structural_telegram():
    if not core.BOT_TOKEN:
        core.STATE["telegram"] = "TELEGRAM_BOT_TOKEN missing"
        return
    try:
        # Telegram identity, webhook and command menu are owned exclusively by YASS MATH FLOW.
        pass
        core.STATE["telegram"] = "configured"
    except Exception as exc:
        core.STATE["telegram"] = str(exc)[:180]


core.evaluate_once = evaluate_structural_once
core.setup_telegram = setup_structural_telegram
core.format_signal = lambda s: ""
_db_init()

for route in core.app.routes:
    if getattr(route, "path", None) == "/telegram/webhook":
        route.endpoint = structural_webhook
        if hasattr(route, "dependant"):
            route.dependant.call = structural_webhook
        break

app = core.app


# Register the independent M5 quick-trade signal stream alongside the M30 engine.
from app import quick_trade_m5  # noqa: E402,F401
from app import asia_sniper  # noqa: E402,F401
