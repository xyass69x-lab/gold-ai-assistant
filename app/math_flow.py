import asyncio
import hashlib
import hmac
import math
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request

load_dotenv()

APP_NAME = "YASS MATH FLOW"
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TWELVE_KEY = os.getenv("TWELVE_DATA_API_KEY", "").strip()
BASE_URL = os.getenv("RENDER_EXTERNAL_URL", "https://gold-ai-assistant.onrender.com").rstrip("/")
WEBHOOK_URL = os.getenv("TELEGRAM_WEBHOOK_URL", f"{BASE_URL}/telegram/webhook").strip()
DB_PATH = Path(os.getenv("YASS_MATH_FLOW_DATABASE_PATH", "/srv/app/data/yass_math_flow.sqlite3"))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
API_URL = "https://api.twelvedata.com/time_series"
POLL_SECONDS = max(60, min(300, int(os.getenv("MATH_FLOW_POLL_SECONDS", "180"))))
CACHE_SECONDS = 25 * 60
MIN_BARS = 220
MIN_SCORE = 78
COOLDOWN_UNTIL = 0.0
CACHE = {"at": 0.0, "bars": None}
STATE = {"status": "starting", "message": "تهيئة محرك YASS MATH FLOW", "last_check": None,
         "last_candle": None, "last_error": None, "price": None, "score": None, "factors": {}}
app = FastAPI(title=APP_NAME, version="1.0.0")


def db():
    return sqlite3.connect(DB_PATH, timeout=20)


def init_db():
    with closing(db()) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS chats(
            chat_id TEXT PRIMARY KEY, active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS signals(
            id INTEGER PRIMARY KEY AUTOINCREMENT, candle_at TEXT UNIQUE NOT NULL,
            side TEXT NOT NULL, entry REAL NOT NULL, stop REAL NOT NULL,
            tp1 REAL NOT NULL, tp2 REAL NOT NULL, score INTEGER NOT NULL,
            reason TEXT NOT NULL, created_at TEXT NOT NULL)""")
        conn.commit()


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def parse_time(s):
    return int(datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp())


def ema(values, period):
    if len(values) < period:
        return [None] * len(values)
    out = [None] * len(values)
    alpha = 2 / (period + 1)
    cur = sum(values[:period]) / period
    out[period - 1] = cur
    for i in range(period, len(values)):
        cur = alpha * values[i] + (1 - alpha) * cur
        out[i] = cur
    return out


def rsi(values, period=14):
    out = [None] * len(values)
    if len(values) <= period:
        return out
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = sum(max(x, 0) for x in changes[:period]) / period
    losses = sum(max(-x, 0) for x in changes[:period]) / period
    def val(g, l):
        return 100.0 if l == 0 and g > 0 else (50.0 if l == 0 else 100 - 100 / (1 + g / l))
    out[period] = val(gains, losses)
    for i in range(period + 1, len(values)):
        ch = changes[i - 1]
        gains = (gains * (period - 1) + max(ch, 0)) / period
        losses = (losses * (period - 1) + max(-ch, 0)) / period
        out[i] = val(gains, losses)
    return out


def atr(bars, period=14):
    tr = []
    for i, b in enumerate(bars):
        pc = bars[i - 1]["close"] if i else b["close"]
        tr.append(max(b["high"] - b["low"], abs(b["high"] - pc), abs(b["low"] - pc)))
    out = [None] * len(bars)
    if len(tr) >= period:
        cur = sum(tr[:period]) / period
        out[period - 1] = cur
        for i in range(period, len(tr)):
            cur = (cur * (period - 1) + tr[i]) / period
            out[i] = cur
    return out


def fetch_backtest_bars():
    """Fetch a longer, isolated historical sample for diagnostics; live engine keeps fetch_bars()."""
    global COOLDOWN_UNTIL
    if time.time() < COOLDOWN_UNTIL:
        raise RuntimeError(f"Twelve Data rate-limit cooldown: {int(COOLDOWN_UNTIL-time.time())}s remaining")
    if not TWELVE_KEY:
        raise RuntimeError("TWELVE_DATA_API_KEY غير مضبوط في إعدادات Render")
    try:
        r = requests.get(API_URL, params={"symbol":"XAU/USD","interval":"30min",
            "outputsize":5000,"timezone":"UTC","apikey":TWELVE_KEY}, timeout=45)
        if r.status_code == 429:
            COOLDOWN_UNTIL = time.time() + 1800
            raise RuntimeError("Twelve Data أعاد 429؛ إيقاف الطلبات لمدة 30 دقيقة لتجنب زيادة الضغط")
        r.raise_for_status()
        payload = r.json()
    except requests.RequestException as e:
        raise RuntimeError(f"تعذر جلب تاريخ XAU/USD للاختبار: {str(e)[:180]}")
    if payload.get("status") == "error" or "values" not in payload:
        raise RuntimeError("Twelve Data: " + str(payload.get("message", "تعذر توفير عينة تاريخية موسعة"))[:180])
    bars = []
    now = int(time.time())
    for x in payload["values"]:
        try:
            o, h, l, c = [float(x[k]) for k in ("open", "high", "low", "close")]
            if min(o, h, l, c) <= 0 or h < max(o, l, c) or l > min(o, h, c):
                continue
            ts = parse_time(x["datetime"])
            if ts + 1800 <= now:
                bars.append({"timestamp": ts, "open": o, "high": h, "low": l, "close": c})
        except (KeyError, TypeError, ValueError):
            continue
    bars.sort(key=lambda x: x["timestamp"])
    bars = list({b["timestamp"]: b for b in bars}.values())
    if len(bars) < MIN_BARS:
        raise RuntimeError(f"البيانات التاريخية المتاحة غير كافية: {len(bars)} شمعة مغلقة")
    return bars


def fetch_bars(force=False):
    global COOLDOWN_UNTIL
    now = time.time()
    if not force and CACHE["bars"] and now - CACHE["at"] < CACHE_SECONDS:
        return CACHE["bars"]
    if now < COOLDOWN_UNTIL:
        raise RuntimeError(f"Twelve Data rate-limit cooldown: {int(COOLDOWN_UNTIL-now)}s remaining")
    if not TWELVE_KEY:
        raise RuntimeError("TWELVE_DATA_API_KEY غير مضبوط في إعدادات Render")
    try:
        r = requests.get(API_URL, params={"symbol":"XAU/USD","interval":"30min",
            "outputsize":500,"timezone":"UTC","apikey":TWELVE_KEY}, timeout=20)
        if r.status_code == 429:
            COOLDOWN_UNTIL = time.time() + 1800
            raise RuntimeError("Twelve Data أعاد 429؛ إيقاف الطلبات لمدة 30 دقيقة لتجنب زيادة الضغط")
        r.raise_for_status()
        payload = r.json()
    except requests.RequestException as e:
        raise RuntimeError(f"تعذر جلب بيانات XAU/USD: {str(e)[:180]}")
    if payload.get("status") == "error" or "values" not in payload:
        raise RuntimeError("Twelve Data: " + str(payload.get("message", "استجابة بيانات غير مكتملة"))[:180])
    bars = []
    for x in payload["values"]:
        try:
            o,h,l,c = [float(x[k]) for k in ("open","high","low","close")]
            if min(o,h,l,c) <= 0 or h < max(o,l,c) or l > min(o,h,c):
                continue
            bar = {"timestamp":parse_time(x["datetime"]),"open":o,"high":h,"low":l,"close":c}
            try:
                if x.get("volume") not in (None, "", "null"):
                    bar["volume"] = float(x["volume"])
            except (TypeError, ValueError):
                pass
            bars.append(bar)
        except (KeyError,TypeError,ValueError):
            continue
    bars.sort(key=lambda x:x["timestamp"])
    uniq = {b["timestamp"]:b for b in bars}
    bars = list(uniq.values())
    # Ignore the still-forming 30-minute candle.
    cutoff = int(time.time()) - 1800
    bars = [b for b in bars if b["timestamp"] + 1800 <= int(time.time())]
    if len(bars) < MIN_BARS:
        raise RuntimeError(f"الشموع المغلقة غير كافية: {len(bars)} من {MIN_BARS}")
    CACHE.update({"at":time.time(),"bars":bars})
    COOLDOWN_UNTIL = 0.0
    return bars


def tg(method, data=None):
    if not BOT_TOKEN:
        return {"ok":False,"description":"TELEGRAM_BOT_TOKEN missing"}
    r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",json=data or {},timeout=15)
    r.raise_for_status()
    result = r.json()
    if not result.get("ok"):
        raise RuntimeError(result.get("description", "Telegram API request failed"))
    return result


def send(chat_id, message):
    return tg("sendMessage",{"chat_id":chat_id,"text":message,"disable_web_page_preview":True})


def broadcast(message):
    with closing(db()) as conn:
        chats = [x[0] for x in conn.execute("SELECT chat_id FROM chats WHERE active=1").fetchall()]
    sent = 0
    for chat_id in chats:
        try:
            if tg("sendMessage",{"chat_id":chat_id,"text":message,"disable_web_page_preview":True}).get("ok"):
                sent += 1
        except Exception:
            pass
    return sent


def format_signal(s):
    side = "شراء 🟢" if s["side"] == "BUY" else "بيع 🔴"
    f = s.get("factors", {})
    zone = f.get("ifvg_zone", ["—", "—"])
    return (
        f"🧮 {APP_NAME} — AMD + IFVG ONLY\\n"
        f"━━━━━━━━━━━━━━\\n"
        f"الأصل: XAU/USD\\nالاتجاه: {side}\\nالإطار: M30\\n"
        f"الدخول المرجعي: {s['entry']:.3f}\\nوقف الخسارة: {s['stop']:.3f}\\n"
        f"الثقة التحليلية: {s.get('confidence', s.get('score', 0))}% (تقدير توافقي غير معاير)\\n"
        f"TP1: {s['tp1']:.3f}\\nTP2: {s['tp2']:.3f}\\n"
        f"━━━━━━━━━━━━━━\\n"
        f"التسلسل: تجميع → تلاعب → IFVG → إعادة اختبار → توزيع\\n"
        f"سحب السيولة: {f.get('manipulation', '—')}\\n"
        f"منطقة IFVG: {zone[0]} — {zone[1]}\\n"
        f"تأكيد التوزيع: جسم الشمعة {f.get('distribution_body_atr', '—')} ATR\\n"
        f"المصدر: Twelve Data XAU/USD Spot — OHLC\\n"
        f"وقت الشمعة: {s['candle_at']}\\n"
        f"تنبيه تحليلي فقط — التنفيذ يدوي، ولا توجد ضمانات للربح."
    )


def store_signal(s):
    with closing(db()) as conn:
        cur = conn.execute("""INSERT OR IGNORE INTO signals
            (candle_at,side,entry,stop,tp1,tp2,score,reason,created_at)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (s["candle_at"],s["side"],s["entry"],s["stop"],s["tp1"],s["tp2"],s["score"],str(s["factors"]),now_iso()))
        conn.commit()
        return cur.rowcount == 1



def analyze(bars, min_score=None, enhanced_confirmation=False):
    """Isolated research branch: AMD + IFVG is the only active signal strategy."""
    return amd_ifvg_analyze(bars)


def evaluate_once():
    bars = fetch_bars()
    result = analyze(bars)
    last = bars[-1]
    STATE.update({"status":"running","message":"محرك MATH FLOW يعمل","last_check":now_iso(),
        "last_candle":datetime.fromtimestamp(last["timestamp"],timezone.utc).isoformat(),
        "price":last["close"],"score":result["score"] if result else None,
        "factors":result["factors"] if result else {}})
    if not result or not result.get("side"):
        STATE["message"] = "لا توجد فرصة تستوفي شروط MATH FLOW حالياً"
        return None
    side = result["side"]
    entry = result["price"]
    signal = {"side":side,"entry":entry,
        "stop":result["stop"], "tp1":result["tp1"], "tp2":result["tp2"],
        "score":result["score"],"factors":result["factors"],
        "candle_at":datetime.fromtimestamp(result["candle_at"], timezone.utc).isoformat()}
    if store_signal(signal):
        broadcast(format_signal(signal))
        STATE["message"] = "تم إصدار إشارة جديدة وإرسالها للمشتركين"
        return signal
    STATE["message"] = "تمت معالجة هذه الشمعة سابقاً؛ لا تكرار للإشارة"
    return None


async def engine_loop():
    await asyncio.sleep(3)
    while True:
        try:
            await asyncio.to_thread(evaluate_once)
            STATE["last_error"] = None
        except Exception as e:
            STATE.update({"status":"error","message":"تعذر تحديث تحليل الذهب","last_error":str(e)[:220],"last_check":now_iso()})
        await asyncio.sleep(POLL_SECONDS)


async def setup_telegram():
    if not BOT_TOKEN:
        STATE["telegram"] = "TELEGRAM_BOT_TOKEN missing"
        return
    commands = [
        {"command":"start","description":"تشغيل وربط البوت"},
        {"command":"help","description":"شرح البوت والأوامر"},
        {"command":"status","description":"حالة المحرك والبيانات"},
        {"command":"signal","description":"آخر فرصة رياضية"},
        {"command":"math","description":"تفاصيل عوامل التحليل"},
        {"command":"results","description":"ملخص الإشارات المسجلة"},
        {"command":"history","description":"آخر الإشارات"},
        {"command":"ymfbacktest","description":"اختبار تاريخي مستقل لـ YASS MATH FLOW"},
        {"command":"fib_backtest","description":"اختبار Fibonacci + Supply/Demand + AVWAP"},
        {"command":"testalert","description":"اختبار وصول التنبيه"},
    ]
    try:
        # Clear queued updates from the previous bot identity/command set.
        tg("setWebhook",{"url":WEBHOOK_URL,"allowed_updates":["message"],"drop_pending_updates":False,
            "secret_token":hashlib.sha256(BOT_TOKEN.encode()).hexdigest()})
        tg("setMyName",{"name":APP_NAME})
        tg("setMyDescription",{"description":"محرك تحليل كمي ورياضي مستقل للذهب XAU/USD. إشارات انتقائية مع الدخول والوقف والأهداف وتفسير عوامل القوة."})
        tg("setMyShortDescription",{"short_description":"إشارات ذهب كمية ورياضية — MATH FLOW"})
        tg("setMyCommands",{"commands":commands})
        STATE["telegram"] = "configured"
    except Exception as e:
        STATE["telegram"] = str(e)[:180]


@app.on_event("startup")
async def startup():
    init_db()
    await setup_telegram()
    asyncio.create_task(engine_loop())


@app.get("/")
def root():
    return {"name":APP_NAME,"status":STATE["status"],"message":STATE["message"]}


@app.get("/health")
def health():
    return {"ok":True,"name":APP_NAME,"version":"1.0.0"}


@app.get("/api/status")
def api_status():
    safe = dict(STATE)
    safe.pop("last_error",None)
    return safe





def run_backtest_job(chat_id):
    try:
        history_bars = fetch_backtest_bars()
        results = run_amd_ifvg_backtest(history_bars, config={"cost_r": 0.05})
        def fmt_pf(x):
            return f"{x:.2f}" if x is not None else "—"
        def fmt_pct(x):
            return f"{x:.1f}%" if x is not None else "—"
        lines = [
            "🧪 YASS MATH FLOW — AMD + IFVG ONLY / XAUUSD M30",
            f"العينة: {len(history_bars)} شمعة M30 مغلقة",
            "الترتيب الإلزامي: Accumulation → Manipulation → IFVG → Retest → Distribution",
            "الدخول من افتتاح الشمعة التالية بعد اكتمال التوزيع.",
            "",
        ]
        for key, label in (("full", "كامل العينة"), ("train", "تدريب 70%"), ("out_of_sample", "خارج العينة 30%")):
            item = results[key]
            lines.extend([
                f"{label}: {item['trades']} صفقة | BUY {item['buy']} / SELL {item['sell']}",
                f"TP1 تحقق: {item['tp1_hits']} ({fmt_pct(item['tp1_success_pct'])})",
                f"Net {item['net_r']:+.2f}R | PF {fmt_pf(item['profit_factor'])} | DD {item['max_drawdown_r']:.2f}R",
                "",
            ])
        lines.extend([
            "التكلفة المفترضة: 0.05R لكل صفقة. TP1 عند 1.5R (50%)، TP2 عند 2.5R (50%)، والوقف يتحول للتعادل بعد TP1.",
            "عند لمس الوقف والهدف في الشمعة نفسها تُحسب أولوية الوقف. بيانات OHLC لا تثبت تدفقاً مؤسسياً أو دفتر أوامر حقيقياً.",
            "هذه نتائج محاكاة بحثية وليست ضماناً أو توصية تداول.",
        ])
        reply = "\n".join(lines)
    except Exception as e:
        reply = "تعذر إكمال اختبار AMD + IFVG: " + str(e)[:180]
    try:
        send(chat_id, reply)
    except Exception:
        pass



def run_fib_supply_demand_job(chat_id):
    """Run an isolated Fibonacci/Supply-Demand/AVWAP historical test."""
    try:
        bars = fetch_backtest_bars()
        result = run_fib_supply_demand_backtest(bars, cost_r=0.05)
        def fmt(section):
            pf = section["profit_factor"]
            pf_text = f"{pf:.2f}" if pf is not None and pf != float("inf") else ("∞" if pf == float("inf") else "—")
            return (
                f"{section['trades']} صفقة | TP1 {section['tp1_success']} | "
                f"خسارة قبل TP1 {section['loss_before_tp1']} | "
                f"صافي {section['net_r']:+.2f}R | متوسط {section['avg_r']:+.3f}R | "
                f"PF {pf_text} | DD {section['max_drawdown_r']:.2f}R | "
                f"BUY {section['buy']} / SELL {section['sell']}"
            )
        lines = [
            "🧪 YASS MATH FLOW — FIBONACCI SUPPLY & DEMAND",
            f"XAU/USD M30 | {result['start']} إلى {result['end']} | {result['bars']} شمعة مغلقة",
            f"تقسيم زمني 70% تدريب / 30% اختبار مستقل | بداية OOS: {result['split_date']}",
            "القواعد الثابتة: Pivot مؤكد 3+3 | اندفاع ≥ 2.5 ATR | ارتداد Fib 0.50–0.786",
            "تداخل منطقة Order Block (آخر شمعة معاكسة) مع نطاق Fib + إغلاق تأكيدي + AVWAP من نقطة بداية الحركة.",
            "الدخول افتتاح الشمعة التالية | SL خلف أصل الحركة/0.786 مع هامش 0.15 ATR.",
            "TP1 1.5R (إغلاق 50%) ثم حماية التعادل | TP2 2.5R | أفق الصفقة 48 شمعة | تكلفة 0.05R.",
            "",
            "النتائج:",
            "كامل العينة: " + fmt(result["full"]),
            "التدريب 70%: " + fmt(result["train"]),
            "خارج العينة 30%: " + fmt(result["out_of_sample"]),
            "",
            "ملاحظات:",
            "• Pivot لا يصبح معروفاً إلا بعد إغلاق 3 شموع تأكيد؛ لا يوجد استخدام لمعلومة مستقبلية قبل التأكيد.",
            "• AVWAP يستخدم حجم المصدر إن توفر، وإلا متوسط السعر النموذجي بوزن متساوٍ كبديل تقريبي.",
            "• محاكاة OHLC محافظة: الوقف أولاً عند تعارض الوقف والهدف داخل الشمعة.",
            "• اختبار بحثي مستقل لا يغيّر محرك AMD/IFVG أو إشارات MATH FLOW الحية.",
            "• التكلفة 0.05R افتراض ثابت؛ لا توجد بيانات سبريد/انزلاق تاريخي فعلي أو فلتر أخبار في هذا الاختبار."
        ]
        send(chat_id, "\n".join(lines))
    except Exception as e:
        try:
            send(chat_id, "تعذر إكمال اختبار Fibonacci Supply & Demand: " + str(e)[:200])
        except Exception:
            pass


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request, background_tasks: BackgroundTasks):
    expected = hashlib.sha256(BOT_TOKEN.encode()).hexdigest() if BOT_TOKEN else ""
    supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token","")
    if not expected or not hmac.compare_digest(supplied,expected):
        raise HTTPException(403,"Webhook authentication failed")
    update = await request.json()
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = str(chat.get("id",""))
    text = str(message.get("text","")).strip()
    if not chat_id or not text:
        return {"ok":True}
    cmd = text.split()[0].split("@")[0].lower()
    if cmd == "/start":
        with closing(db()) as conn:
            conn.execute("INSERT INTO chats(chat_id,active,created_at) VALUES(?,1,?) ON CONFLICT(chat_id) DO UPDATE SET active=1",(chat_id,now_iso()))
            conn.commit()
        reply = f"أهلاً بك في 🧮 {APP_NAME}\nتم ربط المحادثة. ستصلك الإشارات الانتقائية عند اكتمال شروط التحليل.\nاكتب /help لعرض الأوامر."
    elif cmd == "/help":
        reply = ("🧮 YASS MATH FLOW\n"
            "/start — تشغيل وربط البوت\n/status — حالة المحرك والبيانات\n"
            "/signal — آخر فرصة\n/math — عوامل التحليل الرياضي\n"
            "/results — ملخص الإشارات المسجلة\n/history — آخر الإشارات\n"
            "/ymfbacktest — اختبار تاريخي مبدئي للمعادلات\n"
            "/fib_backtest — اختبار Fibonacci + Supply/Demand + AVWAP\n"
            "/testalert — اختبار التنبيه\n"
            "الإشارات تحليلية للذهب XAU/USD فقط، والتنفيذ يدوي. درجة القوة تقيس الأدلة ولا تمثل احتمال الربح.")
    elif cmd == "/status":
        reply = (f"🧮 {APP_NAME}\nالحالة: {STATE.get('status')}\n{STATE.get('message')}\n"
            f"آخر فحص: {STATE.get('last_check')}\nالسعر المرجعي: {STATE.get('price')}\n"
            f"المصدر: Twelve Data XAU/USD Spot\nلا يوجد تنفيذ آلي.")
    elif cmd == "/signal":
        with closing(db()) as conn:
            row = conn.execute("SELECT side,entry,stop,tp1,tp2,score,reason,candle_at FROM signals ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            reply = (f"آخر إشارة مسجلة: {row[0]} XAU/USD\nالدخول {row[1]:.3f} | SL {row[2]:.3f}\n"
                f"TP1 {row[3]:.3f} | TP2 {row[4]:.3f}\nقوة الأدلة {row[5]}/100 وليست نسبة ربح.\n{row[7]}")
        else:
            reply = "لا توجد إشارة مسجلة بعد. " + STATE.get("message","")
    elif cmd == "/math":
        f = STATE.get("factors") or {}
        labels = {
            "trend":"الاتجاه العام", "price_vs_ema200":"السعر مقابل EMA200",
            "ema20":"EMA20", "ema50":"EMA50", "ema200":"EMA200", "rsi":"RSI",
            "rsi_context":"تفسير RSI", "rsi_buy_points":"نقاط RSI للشراء",
            "rsi_sell_points":"نقاط RSI للبيع", "rsi_policy":"سياسة RSI",
            "buy_score":"التقييم الرياضي للشراء", "sell_score":"التقييم الرياضي للبيع",
            "buy_setup":"تأكيد إعداد الشراء", "sell_setup":"تأكيد إعداد البيع",
            "selected_side":"الاتجاه المختار", "signal_filter":"حالة التوصية",
            "momentum":"اتجاه زخم RSI", "atr":"متوسط المدى الحقيقي ATR",
            "volatility_ratio":"نسبة التذبذب", "candle_pressure_proxy":"ضغط الشمعة التقريبي",
            "body_ratio":"قوة جسم الشمعة", "upper_wick_pct":"الذيل العلوي %",
            "lower_wick_pct":"الذيل السفلي %", "efficiency":"كفاءة الحركة",
            "candle_displacement":"تأكيد قوة اندفاع الشمعة",
            "bullish_close_confirmation":"تأكيد إغلاق الشراء",
            "bearish_close_confirmation":"تأكيد إغلاق البيع",
            "bullish_liquidity_reclaim":"استرداد سيولة للشراء",
            "bearish_liquidity_reclaim":"استرداد سيولة للبيع",
            "enhanced_confirmation_mode":"نمط التأكيد",
            "liquidity_sweep":"سحب السيولة من القمم/القيعان",
            "structure":"البنية السعرية", "volume_data":"بيانات الحجم",
            "relative_volume":"الحجم النسبي", "volume_pressure":"ضغط الحجم التقريبي",
            "trend_alignment":"توافق الاتجاه", "signal_filter":"نتيجة شروط الإشارة"
        }
        lines = [f"{labels.get(k,k)}: {v}" for k,v in f.items() if v is not None]
        reply = ("🧮 تقرير MATH FLOW الكامل — آخر شمعة مغلقة M30:\n" +
                 ("\n".join(lines) if lines else "لا توجد بيانات تحليل مكتملة بعد.") +
                 "\n\nملاحظة: ضغط الشمعة تقديري من OHLC، وليس دفتر أوامر أو CVD حقيقياً.")
    elif cmd == "/results":
        with closing(db()) as conn:
            count = conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0]
            last = conn.execute("SELECT side,score,created_at FROM signals ORDER BY id DESC LIMIT 1").fetchone()
        reply = f"📊 ملخص YASS MATH FLOW\nعدد الإشارات المسجلة: {count}\n"
        if last: reply += f"آخر إشارة: {last[0]} | قوة الأدلة {last[1]}/100\n{last[2]}"
        reply += "\nلا نعرض نسبة نجاح قبل تقييم النتائج الفعلية وتتبعها."
    elif cmd == "/history":
        with closing(db()) as conn:
            rows = conn.execute("SELECT side,entry,stop,tp1,tp2,score,created_at FROM signals ORDER BY id DESC LIMIT 10").fetchall()
        reply = "📚 آخر الإشارات:\n" + ("\n".join(f"{i+1}) {r[0]} | دخول {r[1]:.3f} | SL {r[2]:.3f} | TP1 {r[3]:.3f} | TP2 {r[4]:.3f} | {r[5]}/100" for i,r in enumerate(rows)) if rows else "لا توجد إشارات بعد.")
    elif cmd == "/ymfbacktest":
        background_tasks.add_task(run_backtest_job, chat_id)
        reply = "بدأ الاختبار التاريخي الموسع الآن 🧪\nسأرسل التقرير هنا فور اكتماله."
    elif cmd == "/fib_backtest":
        background_tasks.add_task(run_fib_supply_demand_job, chat_id)
        reply = "بدأ الاختبار المستقل لاستراتيجية Fibonacci + Supply/Demand + AVWAP على XAU/USD M30 🧪\nسأرسل نتائج التدريب وخارج العينة عند اكتماله. محرك الإشارات الحي لم يتغير."
    elif cmd == "/testalert":
        try:
            tg("sendMessage",{"chat_id":chat_id,"text":f"🧪 اختبار اتصال {APP_NAME}\nهذه رسالة اختبار وليست توصية تداول."})
            reply = "تم إرسال اختبار التنبيه بنجاح ✅"
        except Exception as e:
            reply = "تعذر إرسال الاختبار: " + str(e)[:120]
    else:
        reply = "الأمر غير معروف. اكتب /help لعرض الأوامر الجديدة."
    try:
        send(chat_id,reply)
    except Exception:
        pass
    return {"ok":True}


# The Render service currently imports app.math_flow:app. Install the Structural-only runtime hooks there.
from app import structural_live as _structural_live  # noqa: E402,F401
