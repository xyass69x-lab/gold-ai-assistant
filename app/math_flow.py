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
from fastapi import FastAPI, HTTPException, Request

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
            bars.append({"timestamp":parse_time(x["datetime"]),"open":o,"high":h,"low":l,"close":c})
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


def analyze(bars):
    closes = [b["close"] for b in bars]
    e20,e50,e200 = ema(closes,20),ema(closes,50),ema(closes,200)
    rs, av = rsi(closes), atr(bars)
    i = len(bars)-1
    b = bars[i]
    if any(x[i] is None for x in (e20,e50,e200,rs,av)) or av[i] <= 0:
        return None
    prior = bars[max(0,i-20):i]
    prev_high = max(x["high"] for x in prior)
    prev_low = min(x["low"] for x in prior)
    rng = max(1e-9,b["high"]-b["low"])
    body = abs(b["close"]-b["open"])
    body_ratio = body/rng
    close_location = (b["close"]-b["low"])/rng
    returns = [abs(closes[j]-closes[j-1]) for j in range(max(1,i-19),i+1)]
    path = sum(returns) or 1e-9
    efficiency = abs(closes[i]-closes[max(0,i-20)])/path
    atr_ratio = av[i]/max(1e-9,sum(av[max(0,i-20):i])/max(1,len(av[max(0,i-20):i])))
    up = closes[i] > e200[i] and e20[i] > e50[i] > e200[i] and e200[i] > e200[i-10]
    down = closes[i] < e200[i] and e20[i] < e50[i] < e200[i] and e200[i] < e200[i-10]
    side = "BUY" if up else ("SELL" if down else None)
    if not side:
        return {"side":None,"score":0,"price":closes[i],"atr":av[i],"factors":{"trend":"غير متوافق"},"candle_at":datetime.fromtimestamp(b["timestamp"],timezone.utc).isoformat()}
    momentum_ok = (52 <= rs[i] <= 69) if side=="BUY" else (31 <= rs[i] <= 48)
    breakout = b["close"] > prev_high if side=="BUY" else b["close"] < prev_low
    pullback = (b["low"] <= e20[i] + .15*av[i] and b["close"]>e20[i]) if side=="BUY" else (b["high"] >= e20[i]-.15*av[i] and b["close"]<e20[i])
    candle_ok = (b["close"]>b["open"] and close_location>=.68) if side=="BUY" else (b["close"]<b["open"] and close_location<=.32)
    # Score is evidence strength, not a probability of winning.
    score = 30
    score += 20 if momentum_ok else 0
    score += 20 if breakout else (14 if pullback else 0)
    score += 15 if candle_ok and body_ratio>=.45 else (7 if candle_ok else 0)
    score += 10 if efficiency>=.35 else (5 if efficiency>=.22 else 0)
    score += 5 if .75<=atr_ratio<=1.8 else 0
    factors = {"trend":"صاعد متناسق" if side=="BUY" else "هابط متناسق",
        "rsi":round(rs[i],1),"momentum":"مؤيد" if momentum_ok else "ضعيف",
        "structure":"اختراق" if breakout else ("ارتداد EMA20" if pullback else "لا يوجد تأكيد"),
        "candle_pressure":round(close_location*100,1),
        "efficiency":round(efficiency,2),"volatility_ratio":round(atr_ratio,2)}
    return {"side":side if score>=MIN_SCORE and (breakout or pullback) and momentum_ok and candle_ok else None,
        "candidate_side":side,"score":min(100,score),"price":closes[i],"atr":av[i],
        "factors":factors,"candle_at":datetime.fromtimestamp(b["timestamp"],timezone.utc).isoformat()}


def tg(method, data=None):
    if not BOT_TOKEN:
        return {"ok":False,"description":"TELEGRAM_BOT_TOKEN missing"}
    r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",json=data or {},timeout=15)
    r.raise_for_status()
    return r.json()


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
    side = "شراء 🟢" if s["side"]=="BUY" else "بيع 🔴"
    f = s["factors"]
    return (f"🧮 {APP_NAME}\n"
        f"━━━━━━━━━━━━━━\n"
        f"الأصل: XAU/USD\nالاتجاه: {side}\nالإطار: M30\n"
        f"الدخول المرجعي: {s['entry']:.3f}\nوقف الخسارة: {s['stop']:.3f}\n"
        f"TP1: {s['tp1']:.3f}\nTP2: {s['tp2']:.3f}\n"
        f"قوة الأدلة الرياضية: {s['score']}/100 (ليست نسبة ربح)\n"
        f"━━━━━━━━━━━━━━\n"
        f"الاتجاه: {f['trend']}\nRSI: {f['rsi']} | الزخم: {f['momentum']}\n"
        f"البنية: {f['structure']}\nضغط الإغلاق: {f['candle_pressure']}%\n"
        f"كفاءة الحركة: {f['efficiency']} | نظام التذبذب: {f['volatility_ratio']}\n"
        f"المصدر: Twelve Data XAU/USD Spot\n"
        f"وقت الشمعة: {s['candle_at']}\n"
        f"تنبيه تحليلي فقط — التنفيذ يدوي، ولا توجد ضمانات للربح.")


def store_signal(s):
    with closing(db()) as conn:
        cur = conn.execute("""INSERT OR IGNORE INTO signals
            (candle_at,side,entry,stop,tp1,tp2,score,reason,created_at)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (s["candle_at"],s["side"],s["entry"],s["stop"],s["tp1"],s["tp2"],s["score"],str(s["factors"]),now_iso()))
        conn.commit()
        return cur.rowcount == 1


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
    risk = 1.25*result["atr"]
    signal = {"side":side,"entry":entry,
        "stop":entry-risk if side=="BUY" else entry+risk,
        "tp1":entry+1.5*result["atr"] if side=="BUY" else entry-1.5*result["atr"],
        "tp2":entry+3.0*result["atr"] if side=="BUY" else entry-3.0*result["atr"],
        "score":result["score"],"factors":result["factors"],"candle_at":result["candle_at"]}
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
        {"command":"testalert","description":"اختبار وصول التنبيه"},
    ]
    try:
        # Clear queued updates from the previous bot identity/command set.
        tg("setWebhook",{"url":WEBHOOK_URL,"allowed_updates":["message"],"drop_pending_updates":True,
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


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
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
        reply = "🧮 عوامل آخر تحليل:\n" + ("\n".join(f"{k}: {v}" for k,v in f.items()) if f else "لا توجد بيانات تحليل مكتملة بعد.")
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
