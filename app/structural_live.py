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
    """Return closed M30 candles plus the current candle (for its opening price and monitoring)."""
    if not core.TWELVE_KEY:
        raise RuntimeError("TWELVE_DATA_API_KEY غير مضبوط في Render")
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
    closed = [b for b in ordered if b["timestamp"] + 1800 <= now]
    current = next((b for b in reversed(ordered) if b["timestamp"] <= now < b["timestamp"] + 1800), None)
    if len(closed) < core.MIN_BARS:
        raise RuntimeError(f"شموع M30 المغلقة غير كافية: {len(closed)}")
    if current is None:
        raise RuntimeError("لم تتوفر شمعة M30 الحالية لتحديد افتتاح الدخول")
    return closed, current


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
        f"الأصل: XAU/USD | الإطار: M30\nالاتجاه: {side}\n"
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


def evaluate_structural_once():
    global _LAST_SIGNAL_CANDLE
    closed, current = _fetch_live_bars()

    # Always manage an existing trade first; no overlapping positions.
    if _trade_row():
        _monitor_open_trade(closed + [current])
        core.STATE.update({"status": "running", "message": "Structural Breakout Retest: متابعة الصفقة المفتوحة",
                           "last_check": core.now_iso(), "last_candle": datetime.fromtimestamp(closed[-1]["timestamp"], timezone.utc).isoformat(),
                           "price": current["close"], "score": None, "factors": {}})
        return None

    # Include the forming candle as the next bar so the final closed candle
    # is evaluated exactly like the backtest's signal candle (entry next open).
    signals = _structural_signals(closed + [current])
    sig = signals[-2]
    candle = closed[-1]
    candle_key = datetime.fromtimestamp(candle["timestamp"], timezone.utc).isoformat()
    core.STATE.update({"status": "running", "message": "Structural Breakout Retest يعمل على M30",
                       "last_check": core.now_iso(), "last_candle": candle_key,
                       "price": current["close"], "score": None, "factors": {}})
    if not sig or candle_key == _LAST_SIGNAL_CANDLE:
        return None
    _LAST_SIGNAL_CANDLE = candle_key
    side = sig["side"]
    entry = float(current["open"])
    stop = entry - SL_DISTANCE if side == "BUY" else entry + SL_DISTANCE
    targets = ([entry + x for x in TARGET_DISTANCES] if side == "BUY"
               else [entry - x for x in TARGET_DISTANCES])
    trade = {"signal_candle": candle_key, "entry_candle_ts": current["timestamp"], "side": side,
             "entry": entry, "stop": stop, "tp1": targets[0], "tp2": targets[1], "tp3": targets[2]}
    with closing(core.db()) as conn:
        cur = conn.execute("""INSERT OR IGNORE INTO structural_trades
            (signal_candle, entry_candle_ts, side, entry, stop, tp1, tp2, tp3, created_at)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (candle_key, current["timestamp"], side, entry, stop, *targets, core.now_iso()))
        conn.commit()
        inserted = cur.rowcount == 1
    if inserted:
        _alert_trade_open(trade)
        core.STATE["message"] = "تم إصدار إشارة Structural وإرسال الدخول والوقف والأهداف الثلاثة"
        return trade
    return None


def _help(chat_id):
    core.send(chat_id,
        f"📊 {core.APP_NAME} — الاستراتيجية الحية الوحيدة\n"
        "Structural Breakout Retest | XAU/USD | M30\n"
        "/start ربط التنبيهات\n/status حالة المحرك\n/signal آخر إشارة محفوظة\n"
        "/results حالة آخر صفقة وأهدافها\n/structbacktest اختبار تاريخي لسنة 2025\n/testalert اختبار وصول التنبيه\n"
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
            core.send(chat_id, "بدأ اختبار Structural Breakout Retest لسنة 2025 على بيانات M30. سأرسل التقرير عند اكتماله.")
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
        core.tg("setWebhook", {"url": core.WEBHOOK_URL, "allowed_updates": ["message"],
                              "drop_pending_updates": False,
                              "secret_token": core.hashlib.sha256(core.BOT_TOKEN.encode()).hexdigest()})
        core.tg("setMyName", {"name": core.APP_NAME})
        core.tg("setMyDescription", {"description": "إشارات Structural Breakout Retest للذهب XAU/USD مع دخول ووقف وثلاثة أهداف ثابتة."})
        core.tg("setMyShortDescription", {"short_description": "Structural Breakout Retest — إشارات الذهب"})
        core.tg("setMyCommands", {"commands": [
            {"command": "start", "description": "ربط التنبيهات"},
            {"command": "help", "description": "شرح الاستراتيجية والأوامر"},
            {"command": "status", "description": "حالة المحرك"},
            {"command": "signal", "description": "آخر إشارة"},
            {"command": "results", "description": "حالة الصفقة والأهداف"},
            {"command": "structbacktest", "description": "اختبار تاريخي Structural لسنة 2025"},
            {"command": "testalert", "description": "اختبار وصول التنبيه"},
        ]})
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


def run_structural_backtest_job(chat_id):
    """One-year 2025 historical backtest using the exact live signal detector and fixed trade distances."""
    import csv
    import io
    import requests

    try:
        url = "https://raw.githubusercontent.com/ejtraderLabs/historical-data/main/XAUUSD/XAUUSDm30.csv"
        response = requests.get(url, timeout=90)
        response.raise_for_status()
        reader = csv.DictReader(io.StringIO(response.text))
        bars = []
        for row in reader:
            stamp = str(row.get("Date", "")).strip()
            if not stamp.startswith("2025-"):
                continue
            try:
                # Source stores XAUUSD prices in cents (e.g. 154385 = 1543.85).
                o, h, lo, c = [float(row[k]) / 100.0 for k in ("open", "high", "low", "close")]
                ts = int(datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
                if min(o, h, lo, c) <= 0 or h < max(o, lo, c) or lo > min(o, h, c):
                    continue
                bars.append({"timestamp": ts, "open": o, "high": h, "low": lo, "close": c})
            except (KeyError, TypeError, ValueError):
                continue
        bars.sort(key=lambda x: x["timestamp"])
        if len(bars) < 500:
            raise RuntimeError(f"البيانات غير كافية لسنة 2025: {len(bars)} شمعة")
        detected = _structural_signals(bars)
        split = int(len(bars) * 0.70)

        def simulate(start, end):
            trades = []
            i = start
            while i < end - 1:
                sig = detected[i]
                if not sig:
                    i += 1
                    continue
                side = sig["side"]
                entry_bar = bars[i + 1]
                entry = entry_bar["open"]
                stop = entry - SL_DISTANCE if side == "BUY" else entry + SL_DISTANCE
                targets = ([entry + x for x in TARGET_DISTANCES] if side == "BUY"
                           else [entry - x for x in TARGET_DISTANCES])
                hits = [False, False, False]
                leg_r = [0.0, 0.0, 0.0]
                exit_index = min(end - 1, i + 1 + MAX_HOLD_BARS)
                for j in range(i + 1, exit_index + 1):
                    b = bars[j]
                    stop_hit = b["low"] <= stop if side == "BUY" else b["high"] >= stop
                    touched = [b["high"] >= targets[k] if side == "BUY" else b["low"] <= targets[k] for k in range(3)]
                    # Conservative OHLC: if stop and any target are touched in one candle, stop wins for all remaining legs.
                    if stop_hit:
                        for k in range(3):
                            if not hits[k]:
                                leg_r[k] = -1.0 / 3.0
                        break
                    for k in range(3):
                        if touched[k] and not hits[k]:
                            hits[k] = True
                            leg_r[k] = TARGET_DISTANCES[k] / SL_DISTANCE / 3.0
                    if all(hits):
                        break
                    if j == exit_index:
                        px = b["close"]
                        move = (px - entry) if side == "BUY" else (entry - px)
                        for k in range(3):
                            if not hits[k]:
                                leg_r[k] = move / SL_DISTANCE / 3.0
                trades.append({"side": side, "r": sum(leg_r), "hits": hits})
                i = max(i + 1, exit_index + 1)
            if not trades:
                return {"trades": 0, "buy": 0, "sell": 0, "tp": [0,0,0], "net": 0.0, "pf": None, "dd": 0.0, "wins": 0}
            values = [t["r"] for t in trades]
            gains = sum(x for x in values if x > 0)
            losses = -sum(x for x in values if x < 0)
            equity = peak = dd = 0.0
            for x in values:
                equity += x
                peak = max(peak, equity)
                dd = max(dd, peak - equity)
            return {"trades":len(trades), "buy":sum(t["side"]=="BUY" for t in trades),
                    "sell":sum(t["side"]=="SELL" for t in trades),
                    "tp":[sum(t["hits"][k] for t in trades) for k in range(3)],
                    "net":sum(values), "pf":gains/losses if losses else (float("inf") if gains else None),
                    "dd":dd, "wins":sum(x>0 for x in values)}

        full = simulate(220, len(bars)-1)
        train = simulate(220, split-1)
        oos = simulate(split, len(bars)-1)
        def pf(x):
            return "∞" if x["pf"] == float("inf") else ("—" if x["pf"] is None else f'{x["pf"]:.2f}')
        def section(label, x):
            return (f'{label}: {x["trades"]} صفقة | BUY {x["buy"]} / SELL {x["sell"]}\\n'
                    f'TP1 {x["tp"][0]} | TP2 {x["tp"][1]} | TP3 {x["tp"][2]}\\n'
                    f'Net {x["net"]:+.2f}R | PF {pf(x)} | DD {x["dd"]:.2f}R | رابحة {x["wins"]}')
        report = [
            "🧪 YASS MATH FLOW — STRUCTURAL BREAKOUT RETEST",
            f'XAU/USD M30 | 2025 | {len(bars)} شمعة | {datetime.fromtimestamp(bars[0]["timestamp"], timezone.utc).date()} إلى {datetime.fromtimestamp(bars[-1]["timestamp"], timezone.utc).date()}',
            "SL $12 ثابت | TP1 $10 | TP2 $15 | TP3 $25 | ثلث الحجم لكل هدف | حد 24 شمعة",
            "دخول افتتاح الشمعة التالية؛ الوقف أولاً عند تعارضه مع هدف داخل الشمعة.",
            "تقسيم زمني: 70% تدريب / 30% خارج العينة.",
            "",
            section("كامل العينة", full), "", section("التدريب 70%", train), "",
            section("خارج العينة 30%", oos), "",
            "مهم: مصدر OHLC لا يوفر سبريد/عمولة/انزلاق تاريخي موثقاً؛ لم تُحتسب. نتائج محاكاة وليست ضماناً."
        ]
        core.send(chat_id, "\\n".join(report))
    except Exception as exc:
        try:
            core.send(chat_id, "تعذر إكمال Structural Backtest: " + str(exc)[:220])
        except Exception:
            pass
