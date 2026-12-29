import asyncio
import hmac
import hashlib
import math
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field, ValidationError

from app.market_data import MarketClosedError, fetch_market_data
from app.strategy_mtf import analyze_mtf
from app.scalp_strategy import analyze_scalp
from app.structure_strategy import analyze_structure
from app.trade_tracker import evaluate_trade_candle
from app.pattern_results import scan_patterns, weekly_results
from app.confluence_engine import analyze_confluence
from app.gtc_structure_v2 import analyze_gtc_structure, format_gtc_signal
from app.structural_fixed_points_test import run_structural_fixed_points_test

def fetch_structural_test_bars():
    key = os.getenv('TWELVE_DATA_API_KEY', '').strip()
    if not key:
        raise RuntimeError('TWELVE_DATA_API_KEY غير مضبوط في خدمة الاختبار')
    response = requests.get(
        'https://api.twelvedata.com/time_series',
        params={'symbol': 'XAU/USD', 'interval': '30min', 'outputsize': 5000, 'apikey': key, 'format': 'JSON'},
        timeout=45,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get('status') == 'error' or not payload.get('values'):
        raise RuntimeError(str(payload.get('message') or payload)[:220])
    bars = []
    for item in reversed(payload['values']):
        stamp = datetime.fromisoformat(item['datetime'].replace('Z', '+00:00')).replace(tzinfo=timezone.utc).timestamp()
        bars.append({'timestamp': stamp, 'open': float(item['open']), 'high': float(item['high']), 'low': float(item['low']), 'close': float(item['close']), 'volume': float(item.get('volume') or 0)})
    return bars


load_dotenv()


def safe_test_mode():
    """True disables all Telegram webhook registration and outbound messages."""
    return os.getenv("SAFE_TEST_MODE", "false").strip().lower() in {"1", "true", "yes", "on"}


APP_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("DATABASE_PATH", str(APP_DIR.parent / "data" / "signals.db")))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="YASS PRIME AI", version="0.7.0")
LATEST = {"status": "waiting", "message": "لا توجد إشارات بعد", "updated": None}
HISTORY = []
MAX_HISTORY = 200


class Signal(BaseModel):
    symbol: str = Field(default="XAUUSD", min_length=3, max_length=20)
    side: str = Field(min_length=3, max_length=4)
    entry: float = Field(gt=0)
    stop_loss: float = Field(gt=0)
    take_profit: float = Field(gt=0)
    take_profit_1: Optional[float] = Field(default=None, gt=0)
    take_profit_3: Optional[float] = Field(default=None, gt=0)
    timeframe: str = Field(default="5m", min_length=1, max_length=24)
    reason: str = Field(default="إشارة من استراتيجية TradingView", max_length=500)
    confidence: Optional[int] = Field(default=None, ge=0, le=100)

    class Config:
        extra = "forbid"


def _db():
    return sqlite3.connect(DB_PATH, timeout=15)


def init_db():
    with closing(_db()) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL, side TEXT NOT NULL,
                entry REAL NOT NULL, stop_loss REAL NOT NULL,
                take_profit REAL NOT NULL, take_profit_1 REAL, timeframe TEXT NOT NULL,
                reason TEXT NOT NULL, rr REAL NOT NULL,
                updated TEXT NOT NULL, telegram INTEGER NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS gtc_structure_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                candle_at TEXT NOT NULL UNIQUE,
                side TEXT NOT NULL,
                confidence INTEGER NOT NULL,
                message TEXT NOT NULL,
                sent INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                sent_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS processed_candles (
                symbol TEXT NOT NULL, timeframe TEXT NOT NULL,
                candle_at TEXT NOT NULL,
                PRIMARY KEY (symbol, timeframe, candle_at)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS notification_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                signal_id INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                candle_at TEXT NOT NULL,
                message TEXT NOT NULL,
                sent INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                created_at TEXT NOT NULL,
                sent_at TEXT,
                UNIQUE(symbol, timeframe, candle_at)
            )
        """)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(signals)").fetchall()}
        migrations = {
            "take_profit_1": "REAL",
            "take_profit_3": "REAL",
            "candle_at": "TEXT",
            "status": "TEXT NOT NULL DEFAULT 'UNTRACKED'",
            "tp1_hit": "INTEGER NOT NULL DEFAULT 0",
            "last_checked_candle": "INTEGER",
            "exit_price": "REAL",
            "closed_at": "TEXT",
        }
        for column, definition in migrations.items():
            if column not in columns:
                conn.execute(f"ALTER TABLE signals ADD COLUMN {column} {definition}")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS trade_event_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                signal_id INTEGER NOT NULL,
                event_key TEXT NOT NULL,
                message TEXT NOT NULL,
                sent INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                created_at TEXT NOT NULL,
                sent_at TEXT,
                UNIQUE(signal_id, event_key)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS market_report_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                candle_at TEXT NOT NULL UNIQUE,
                message TEXT NOT NULL,
                sent INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                created_at TEXT NOT NULL,
                sent_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS telegram_chats (
                chat_id TEXT PRIMARY KEY,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            )
        """)
        conn.commit()


def active_trades_report():
    with closing(_db()) as conn:
        rows = conn.execute("""
            SELECT id, side, entry, stop_loss, take_profit_1, take_profit, take_profit_3, status, tp1_hit
            FROM signals WHERE status IN ('OPEN','TP1_HIT','TP2_HIT')
            ORDER BY id DESC LIMIT 20
        """).fetchall()
    if not rows:
        return "لا توجد صفقات مفتوحة حالياً."
    lines = ["📋 متابعة الصفقات النشطة — XAU/USD"]
    for signal_id, side, entry, stop, tp1, tp2, tp3, status, tp1_hit in rows:
        phase = "تم تحقيق TP1 — إدارة المتبقي يدوية" if tp1_hit else "بانتظار TP1"
        lines.append(
            f"#{signal_id} {side} | دخول {entry} | الوقف الأصلي {stop} | "
            f"TP1 {tp1} | TP2 {tp2} | TP3 {tp3} | {phase}"
        )
    return "\n".join(lines)


def save_telegram_chat(chat_id: str):
    with closing(_db()) as conn:
        conn.execute("""
            INSERT INTO telegram_chats (chat_id, active, created_at)
            VALUES (?, 1, ?)
            ON CONFLICT(chat_id) DO UPDATE SET active=1
        """, (str(chat_id), datetime.now(timezone.utc).isoformat()))
        conn.commit()


def load_history():
    global HISTORY, LATEST
    with closing(_db()) as conn:
        rows = conn.execute("""
            SELECT symbol, side, entry, stop_loss, take_profit, take_profit_1, take_profit_3,
                   timeframe, reason, rr, updated, telegram, status, tp1_hit,
                   exit_price, closed_at
            FROM signals ORDER BY id DESC LIMIT ?
        """, (MAX_HISTORY,)).fetchall()
    HISTORY = [
        dict(zip(("symbol", "side", "entry", "stop_loss", "take_profit", "take_profit_1", "take_profit_3",
                  "timeframe", "reason", "rr", "updated", "telegram", "status",
                  "tp1_hit", "exit_price", "closed_at"), row))
        for row in rows
    ]
    if HISTORY:
        item = HISTORY[0]
        LATEST = {"status": "signal", "message": f'{item["side"]} XAU/USD', **item}


init_db()
load_history()

ENGINE_STATE = {
    "status": "starting",
    "message": "يتم تهيئة محرك تحليل الذهب",
    "source": "XAUS chart OHLC (Yahoo Finance proxy)",
    "live_price_source": "BiQuote XAUUSD MT5 quote",
    "timeframe": "M5/M15/H1/H4",
    "price": None,
    "last_candle": None,
    "last_checked": None,
    "last_error": None,
    "indicators": {},
}
ENGINE_TASK = None
ENGINE_POLL_SECONDS = max(30, min(60, int(os.getenv("ENGINE_POLL_SECONDS", "30"))))


def validate_signal(s: Signal) -> float:
    if s.symbol.upper().replace("/", "").replace(" ", "") not in ("XAUUSD", "GOLD"):
        raise HTTPException(400, "هذا المشروع مخصص للذهب XAU/USD فقط")

    side = s.side.upper()
    if side not in ("BUY", "SELL"):
        raise HTTPException(400, "side must be BUY or SELL")

    # Legacy TradingView alerts may omit TP1. Derive a consistent partial-exit
    # level so the trade tracker never compares a price with None.
    if s.take_profit_1 is None:
        s.take_profit_1 = round((s.entry + s.take_profit) / 2.0, 6)
    if s.take_profit_3 is None:
        s.take_profit_3 = round(s.entry + 1.5 * (s.take_profit - s.entry), 6)

    prices = (s.entry, s.stop_loss, s.take_profit, s.take_profit_1, s.take_profit_3)
    if not all(math.isfinite(v) and v > 0 for v in prices):
        raise HTTPException(400, "يجب أن تكون جميع الأسعار أرقاماً موجبة وصالحة")

    if side == "BUY" and not (s.stop_loss < s.entry < s.take_profit_1 < s.take_profit < s.take_profit_3):
        raise HTTPException(400, "ترتيب أهداف الشراء غير صحيح")
    if side == "SELL" and not (s.take_profit_3 < s.take_profit < s.take_profit_1 < s.entry < s.stop_loss):
        raise HTTPException(400, "ترتيب أهداف البيع غير صحيح")

    risk = abs(s.entry - s.stop_loss)
    reward = abs(s.take_profit_3 - s.entry)
    if risk <= 0:
        raise HTTPException(400, "مسافة وقف الخسارة غير صالحة")
    rr = reward / risk
    # Avoid rejecting exact 2R targets due to floating-point rounding.
    if not math.isfinite(rr) or rr < 2 - 1e-9:
        raise HTTPException(400, "تم رفض الإشارة: العائد إلى المخاطرة أقل من 1:2")
    return rr


def configure_telegram_webhook():
    if safe_test_mode():
        return False, "SAFE_TEST_MODE enabled; Telegram webhook registration is disabled"
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return False, "TELEGRAM_BOT_TOKEN is missing"
    url = os.getenv("TELEGRAM_WEBHOOK_URL", "https://gold-ai-assistant.onrender.com/telegram/webhook").strip()
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/setWebhook",
            json={"url": url, "allowed_updates": ["message"], "drop_pending_updates": False, "secret_token": hashlib.sha256(token.encode()).hexdigest()},
            timeout=15,
        )
        response.raise_for_status()
        data = response.json()
        return bool(data.get("ok")), data.get("description", "webhook configured")
    except (requests.RequestException, ValueError) as exc:
        return False, str(exc)[:250]


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    if safe_test_mode():
        raise HTTPException(503, "Telegram is disabled in safe test mode")
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    expected_secret = hashlib.sha256(token.encode()).hexdigest() if token else ""
    supplied_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not token or not hmac.compare_digest(supplied_secret, expected_secret):
        raise HTTPException(503, "Telegram webhook authentication failed")
    try:
        update = await request.json()
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        chat_id = str(chat.get("id", ""))
        # Telegram chat IDs are learned from incoming updates; do not require a preconfigured chat ID for /start.
        if not chat_id:
            return {"ok": True, "ignored": True}
        text = str(message.get("text", "")).strip()
        command = text.split()[0].split("@")[0].lower() if text else ""
        if command == "/start":
            save_telegram_chat(chat_id)
            reply = (
                "مرحباً بك في Gold AI Assistant 🟡\n"
                "تم ربط المحادثة بنجاح. ستصلك هنا إشعارات إشارات الذهب عند توفرها.\n"
                "الأوامر المتاحة: /status و /trades و /backtest و /help"
            )
        elif command == "/help":
            reply = "هذا البوت يرسل إشعارات تحليل الذهب فقط، ولا ينفذ صفقات. الأوامر: /results لنتائج الأسبوع، /status للحالة، /trades للصفقات النشطة، /backtest للاختبار التاريخي، /testalert لاختبار التنبيه."
        elif command == "/status":
            state = ENGINE_STATE.get("status", "unknown")
            detail = ENGINE_STATE.get("message", "")
            error_detail = str(ENGINE_STATE.get("last_error") or "").strip()
            # Never expose API credentials in Telegram diagnostics.
            error_detail = error_detail.replace("apikey=", "apikey=[مخفي]&")
            with closing(_db()) as conn:
                active_count = conn.execute("SELECT COUNT(*) FROM signals WHERE status IN ('OPEN','TP1_HIT','TP2_HIT')").fetchone()[0]
            diagnostic = f"\nتفاصيل الخطأ: {error_detail[:240]}" if state == "error" and error_detail else ""
            reply = f"حالة محرك الذهب: {state}\n{detail}{diagnostic}\nالصفقات النشطة: {active_count}\nالمصدر: {ENGINE_STATE.get('source', 'غير متاح')}."
        elif text.lower() == "test":
            reply = "تم اختبار اتصال Telegram بنجاح ✅"
        elif command == "/testalert":
            test_sent, test_note = telegram_send(
                "🧪 اختبار تجريبي لإشعارات Gold AI Assistant\n"
                "هذه رسالة اختبار فقط وليست توصية تداول.\n"
                "لا توجد صفقة حقيقية أو دخول أو أهداف في هذا الاختبار."
            )
            reply = (
                "✅ تم إرسال إشعار الاختبار إلى المحادثات المسجلة."
                if test_sent else f"❌ تعذر إرسال إشعار الاختبار: {test_note}"
            )
        elif command == "/results":
            reply = weekly_results(_db)
        elif command == "/trades":
            reply = active_trades_report()
        elif command == "/backtest":
            try:
                from app.backtest_suite import run_backtest_suite
                reply = await asyncio.to_thread(run_backtest_suite)
            except Exception as exc:
                reply = f"⚠️ تعذر إكمال الاختبار التاريخي: {str(exc)[:250]}"
        elif command == "/structural_fixed_test":
            try:
                bars = await asyncio.to_thread(fetch_structural_test_bars)
                result = await asyncio.to_thread(run_structural_fixed_points_test, bars)
                def section(name, stats):
                    pf = stats["profit_factor"]
                    pf_text = "—" if pf is None else f"{pf:.2f}"
                    return (
                        f"{name}: {stats['trades']} صفقة | TP1 {stats['tp1_hit']} | "
                        f"TP2 {stats['tp2_hit']} | TP3 {stats['tp3_hit']}\\n"
                        f"الصافي: ${stats['net_usd']:.2f} ({stats['net_r']:.2f}R) | "
                        f"PF {pf_text} | DD ${stats['max_drawdown_usd']:.2f}"
                    )
                reply = (
                    "🧪 STRUCTURAL FIXED POINTS — RESEARCH ONLY\\n"
                    f"البيانات: {result['bars']} شمعة M30\\n"
                    "SL $12 ثابت | TP1 $10 / TP2 $15 / TP3 $25 — ثلث لكل هدف\\n"
                    "الوقف لا يتحرك | الدخول افتتاح الشمعة التالية\\n"
                    "تنبيه: السبريد والانزلاق والعمولة غير محسوبة.\\n"
                    "━━━━━━━━━━━━━━━━━━\\n"
                    + section("FULL", result["full"]) + "\\n"
                    + section("TRAIN", result["train"]) + "\\n"
                    + section("OOS", result["oos"])
                )
            except Exception as exc:
                reply = f"⚠️ تعذر إكمال اختبار Structural Fixed Points: {str(exc)[:250]}"
        else:
            return {"ok": True, "ignored": True}
        sent, note = telegram_send_to_chat(chat_id, reply)
        if not sent:
            print(f"Telegram command reply failed for {command or 'message'} in chat {chat_id}: {note}")
            raise HTTPException(502, f"Telegram send failed: {note}")
        return {"ok": True}
    except HTTPException:
        raise
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(400, "Invalid Telegram update")


def _telegram_message_chunks(message: str, limit: int = 4000):
    """Split long plain-text replies below Telegram's 4096-character limit."""
    remaining = str(message or "")
    chunks = []
    while len(remaining) > limit:
        split_at = remaining.rfind("\n", 0, limit + 1)
        if split_at < limit // 2:
            split_at = limit
        chunks.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].lstrip()
    if remaining or not chunks:
        chunks.append(remaining)
    return [chunk for chunk in chunks if chunk]


def telegram_send_to_chat(chat_id: str, message: str):
    if safe_test_mode():
        return False, "Telegram outbound delivery disabled by SAFE_TEST_MODE"
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return False, "TELEGRAM_BOT_TOKEN is missing"
    try:
        for index, chunk in enumerate(_telegram_message_chunks(message), start=1):
            response = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": chunk},
                timeout=10,
            )
            try:
                data = response.json()
            except ValueError:
                data = {}
            if not response.ok or not data.get("ok"):
                description = str(data.get("description") or response.text or "Unknown Telegram API error")
                error_code = data.get("error_code", response.status_code)
                note = f"Telegram API {error_code}: {description}"[:350]
                print(f"Telegram sendMessage failed for chat {chat_id}, part {index}/{len(_telegram_message_chunks(message))}: {note}")
                return False, note
        return True, "sent"
    except requests.RequestException as exc:
        note = f"Telegram network error: {exc}"[:350]
        print(f"Telegram sendMessage request failed for chat {chat_id}: {note}")
        return False, note


def telegram_send(message: str):
    if safe_test_mode():
        return False, "Telegram outbound delivery disabled by SAFE_TEST_MODE"
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return False, "TELEGRAM_BOT_TOKEN is missing"

    with closing(_db()) as conn:
        rows = conn.execute(
            "SELECT chat_id FROM telegram_chats WHERE active=1"
        ).fetchall()
    chat_ids = [str(row[0]) for row in rows]

    # Optional fallback for an explicitly configured chat ID.
    if not chat_ids:
        fallback = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        if fallback:
            chat_ids = [fallback]
    if not chat_ids:
        return False, "No Telegram chats registered; send /start to the bot."

    results = [telegram_send_to_chat(chat_id, message) for chat_id in chat_ids]
    successful = sum(1 for sent, _ in results if sent)
    if successful == len(chat_ids):
        return True, f"sent to {successful} chat(s)"
    errors = [note for sent, note in results if not sent]
    return False, "; ".join(errors)[:250]


def _signal_message(signal: Signal, rr: float, source: str):
    return (
        "🟡 GOLD AI ASSISTANT — تحليل مستقل\n"
        f"إشارة {signal.side.upper()} — XAU/USD\n"
        f"الإطار: {signal.timeframe}\n"
        f"الدخول المرجعي: {signal.entry}\n"
        f"وقف الخسارة: {signal.stop_loss}\n"
        f"TP1: {signal.take_profit_1 if signal.take_profit_1 is not None else 'غير محدد'}\n"
        f"TP2: {signal.take_profit}\n"
        f"TP3: {signal.take_profit_3}\n"
        f"العائد/المخاطرة إلى TP3: 1:{rr:.2f}\n"
        + (f"الجودة الفنية: {signal.confidence}/100 (ليست نسبة احتمال الربح)\n" if signal.confidence is not None else "")
        + "إدارة الصفقة: تنبيه عند الأهداف؛ بعد TP1 تبقى إدارة الكمية المتبقية بقرارك، دون إغلاق أو نقل وقف تلقائي.\n"
        "صلاحية المتابعة: 24 ساعة من إشارة الدخول.\n"
        f"السبب: {signal.reason}\n"
        f"المصدر: {source}\n"
        "تنبيه: الإشارة تحليلية وليست ضماناً للربح؛ تحقق من السعر الحالي والسبريد قبل التنفيذ."
    )


def queue_gtc_structure_signal(market_data, candle_at):
    """Queue one independent GTC Structure alert per closed M5 candle."""
    try:
        candidate = analyze_gtc_structure(market_data)
        if not candidate:
            return
        message = format_gtc_signal(candidate)
        with closing(_db()) as conn:
            conn.execute("""
                INSERT OR IGNORE INTO gtc_structure_outbox
                (candle_at, side, confidence, message, created_at)
                VALUES (?, ?, ?, ?, ?)
            """, (
                candle_at, candidate["side"], candidate["confidence"],
                message, datetime.now(timezone.utc).isoformat(),
            ))
            conn.commit()
    except Exception as exc:
        # An independent school must never interrupt the existing signal engine.
        print(f"GTC_STRUCTURE_WARNING {type(exc).__name__}: {str(exc)[:180]}", flush=True)


def deliver_pending_gtc_structure():
    with closing(_db()) as conn:
        rows = conn.execute("""
            SELECT id, message FROM gtc_structure_outbox
            WHERE sent=0 ORDER BY id LIMIT 10
        """).fetchall()
    for signal_id, message in rows:
        sent, note = telegram_send(message)
        if sent:
            with closing(_db()) as conn:
                conn.execute("""
                    UPDATE gtc_structure_outbox SET sent=1, sent_at=? WHERE id=?
                """, (datetime.now(timezone.utc).isoformat(), signal_id))
                conn.commit()
        else:
            print(f"GTC_STRUCTURE_DELIVERY_PENDING id={signal_id} reason={note[:160]}", flush=True)


def persist_engine_result(
    candle_at: str,
    signal: Optional[Signal],
    rr: Optional[float],
    source: str,
    retry_pending: bool = False,
):
    """Atomically claim a candle; leave pending-entry candles eligible for retry."""
    with closing(_db()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        # A no-signal evaluation must not consume this candle: provider data
        # can arrive late, and a valid signal may appear within the entry window.
        if signal is None or rr is None:
            conn.rollback()
            return False
        claimed = conn.execute(
            "INSERT OR IGNORE INTO processed_candles(symbol,timeframe,candle_at) VALUES(?,?,?)",
            ("XAUUSD", "5m", candle_at),
        )
        if claimed.rowcount == 0:
            conn.commit()
            return False

        if signal is not None and rr is not None:
            now = datetime.now(timezone.utc).isoformat()
            message = _signal_message(signal, rr, source)
            cursor = conn.execute("""
                INSERT INTO signals
                (symbol, side, entry, stop_loss, take_profit, take_profit_1, take_profit_3, timeframe,
                 reason, rr, updated, telegram, candle_at, status, tp1_hit)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 'OPEN', 0)
            """, (
                "XAUUSD", signal.side.upper(), signal.entry, signal.stop_loss,
                signal.take_profit, signal.take_profit_1, signal.take_profit_3, signal.timeframe,
                signal.reason, rr, now, candle_at,
            ))
            conn.execute("""
                INSERT OR IGNORE INTO notification_outbox
                (signal_id, symbol, timeframe, candle_at, message, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (cursor.lastrowid, "XAUUSD", "5m", candle_at, message, now))
        conn.commit()
        return True


def track_open_trades(candles, now=None):
    """Track target milestones and issue advisory continuation/reversal alerts."""
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    completed = sorted(
        [bar for bar in candles if bar["timestamp"] + 5 * 60 <= now],
        key=lambda bar: bar["timestamp"],
    )
    with closing(_db()) as conn:
        rows = conn.execute("""
            SELECT id, side, entry, stop_loss, take_profit_1, take_profit, take_profit_3,
                   candle_at, status, tp1_hit, last_checked_candle
            FROM signals WHERE status IN ('OPEN', 'TP1_HIT', 'TP2_HIT') AND candle_at IS NOT NULL
        """).fetchall()

    for row in rows:
        signal_id, side, entry, stop, tp1, tp2, tp3, candle_at, status, tp1_hit, last_checked = row
        try:
            signal_ts = datetime.fromisoformat(candle_at.replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError):
            continue
        current_status = status
        current_tp1 = bool(tp1_hit)
        tp1_before_loop = current_tp1
        current_tp2 = status == "TP2_HIT"
        last_ts = last_checked or int(signal_ts)
        for bar in completed:
            ts = bar["timestamp"]
            if ts <= signal_ts or ts <= last_ts:
                continue
            new_status, new_tp1, new_tp2, events, exit_price = evaluate_trade_candle(
                side, entry, stop, tp1, tp2, tp3, current_tp1, current_tp2, bar
            )
            with closing(_db()) as conn:
                conn.execute("""
                    UPDATE signals SET status=?, tp1_hit=?, last_checked_candle=?,
                        exit_price=COALESCE(?, exit_price),
                        closed_at=CASE WHEN ? IN ('TP3_HIT','STOP_LOSS','STOP_AFTER_TP1') THEN ? ELSE closed_at END
                    WHERE id=?
                """, (
                    new_status, int(new_tp1), ts, exit_price, new_status,
                    datetime.now(timezone.utc).isoformat(), signal_id,
                ))
                labels = {
                    "TP1": f"🎯 وصل السعر إلى TP1 للصفقة #{signal_id}. راجع الصفقة؛ إدارة الكمية المتبقية والقرار التالي بيدك.",
                    "TP2": f"🎯 وصل السعر إلى TP2 للصفقة #{signal_id}. هذا تنبيه فقط، والقرار بيدك.",
                    "TP3": f"🏁 وصل السعر إلى TP3 للصفقة #{signal_id}. تحقق الهدف الممتد.",
                    "STOP_LOSS": f"🛑 وصل السعر إلى وقف الخسارة الأصلي للصفقة #{signal_id} قبل TP1.",
                    "STOP_AFTER_TP1": f"⚠️ بعد تحقق TP1، عاد السعر إلى مستوى الوقف الأصلي للصفقة #{signal_id}. راجع قرار الخروج.",
                }
                for event in events:
                    event_key = f"{event}:{ts}"
                    conn.execute("""
                        INSERT OR IGNORE INTO trade_event_outbox
                        (signal_id, event_key, message, created_at)
                        VALUES (?, ?, ?, ?)
                    """, (signal_id, event_key, labels[event], datetime.now(timezone.utc).isoformat()))
                conn.commit()
            current_status, current_tp1, current_tp2, last_ts = new_status, new_tp1, new_tp2, ts
            if current_status not in ("OPEN", "TP1_HIT", "TP2_HIT"):
                break
            if ts - signal_ts >= 288 * 5 * 60:
                current_status = "EXPIRED"
                with closing(_db()) as conn:
                    conn.execute("""
                        UPDATE signals SET status='EXPIRED', closed_at=?
                        WHERE id=? AND status IN ('OPEN','TP1_HIT','TP2_HIT')
                    """, (datetime.now(timezone.utc).isoformat(), signal_id))
                    conn.execute("""
                        INSERT OR IGNORE INTO trade_event_outbox
                        (signal_id, event_key, message, created_at)
                        VALUES (?, ?, ?, ?)
                    """, (
                        signal_id, f"EXPIRED:{ts}",
                        f"⌛ انتهت صلاحية متابعة الصفقة #{signal_id} بعد 24 ساعة.",
                        datetime.now(timezone.utc).isoformat(),
                    ))
                    conn.commit()
                break

        # After TP1, send at most one initial continuation alert and one later
        # reversal warning. These are advisory only; the bot never closes or
        # modifies a position and never moves the stop automatically.
        if tp1_before_loop and current_status in ("TP1_HIT", "TP2_HIT") and len(completed) >= 55:
            from app.strategy_mtf import ema
            recent = completed[-60:]
            closes = [float(x["close"]) for x in recent]
            e20, e50 = ema(closes, 20), ema(closes, 50)
            k = len(closes) - 1
            last_bar, prior_bar = recent[-1], recent[-2]
            if e20[k] is not None and e50[k] is not None:
                if side == "BUY":
                    continuation = closes[k] > e20[k] > e50[k] and closes[k] >= closes[k-1]
                    reversal = closes[k] < e20[k] and closes[k-1] < e20[k-1] and last_bar["close"] < last_bar["open"]
                else:
                    continuation = closes[k] < e20[k] < e50[k] and closes[k] <= closes[k-1]
                    reversal = closes[k] > e20[k] and closes[k-1] > e20[k-1] and last_bar["close"] > last_bar["open"]
                advice = None
                if reversal:
                    advice = ("POST_TP1_EXIT_WARNING", f"⚠️ تنبيه انعكاس للصفقة #{signal_id}: أغلقت شمعتان M5 عكس الصفقة حول EMA20. راجع إمكانية تأمين الربح أو الخروج؛ لا يوجد إغلاق تلقائي.")
                elif continuation:
                    advice = ("POST_TP1_CONTINUE", f"📈 متابعة الصفقة #{signal_id}: الاتجاه والزخم على M5 ما زالا داعمين للاستمرار بعد TP1. هذا تقييم فني وليس ضماناً.")
                if advice:
                    event_key, message = advice
                    with closing(_db()) as conn:
                        already = conn.execute(
                            "SELECT 1 FROM trade_event_outbox WHERE signal_id=? AND event_key=?",
                            (signal_id, event_key),
                        ).fetchone()
                        if not already:
                            conn.execute("""
                                INSERT OR IGNORE INTO trade_event_outbox
                                (signal_id, event_key, message, created_at)
                                VALUES (?, ?, ?, ?)
                            """, (signal_id, event_key, message, datetime.now(timezone.utc).isoformat()))
                            conn.commit()

def deliver_pending_trade_events(limit: int = 20):
    with closing(_db()) as conn:
        pending = conn.execute("""
            SELECT id, message FROM trade_event_outbox
            WHERE sent=0 ORDER BY id LIMIT ?
        """, (limit,)).fetchall()
    for event_id, message in pending:
        sent, note = telegram_send(message)
        print(f"TRADE_EVENT_DELIVERY event_id={event_id} sent={sent} status={note}", flush=True)
        with closing(_db()) as conn:
            conn.execute("""
                UPDATE trade_event_outbox SET sent=?, attempts=attempts+1,
                    last_error=?, sent_at=? WHERE id=? AND sent=0
            """, (
                int(sent), None if sent else note,
                datetime.now(timezone.utc).isoformat() if sent else None,
                event_id,
            ))
            conn.commit()


def deliver_pending_notifications(limit: int = 10):
    with closing(_db()) as conn:
        # Never send alerts for a candle that is no longer actionable.
        conn.execute("""
            UPDATE notification_outbox
            SET sent=1, last_error='expired: market candle older than 90 minutes'
            WHERE sent=0 AND datetime(candle_at) < datetime('now', '-90 minutes')
        """)
        expired_count = conn.execute("SELECT changes()").fetchone()[0]
        conn.commit()
        if expired_count:
            print(f"NOTIFICATION_EXPIRED count={expired_count}", flush=True)
        pending = conn.execute("""
            SELECT id, signal_id, message FROM notification_outbox
            WHERE sent=0 AND datetime(candle_at) >= datetime('now', '-90 minutes')
            ORDER BY id LIMIT ?
        """, (limit,)).fetchall()

    if pending:
        print(f"NOTIFICATION_DELIVERY_ATTEMPT count={len(pending)}", flush=True)
    for outbox_id, signal_id, message in pending:
        sent, note = telegram_send(message)
        print(f"SIGNAL_NOTIFICATION_DELIVERY outbox_id={outbox_id} signal_id={signal_id} sent={sent} status={note}", flush=True)
        with closing(_db()) as conn:
            conn.execute("""
                UPDATE notification_outbox
                SET sent=?, attempts=attempts+1, last_error=?, sent_at=?
                WHERE id=? AND sent=0
            """, (
                int(sent), None if sent else note,
                datetime.now(timezone.utc).isoformat() if sent else None,
                outbox_id,
            ))
            if sent:
                conn.execute("UPDATE signals SET telegram=1 WHERE id=?", (signal_id,))
            conn.commit()



def build_market_report(candles, snapshot):
    """Build an informational 30-minute XAU/USD market map; never creates a trade signal."""
    now = datetime.now(timezone.utc)
    completed = [
        bar for bar in candles
        if bar["timestamp"] + 5 * 60 <= now.timestamp()
    ]
    recent = completed[-288:]
    price = float(snapshot["price"])
    candle_open = datetime.fromisoformat(snapshot["candle_at"].replace("Z", "+00:00"))
    candle_close = candle_open.timestamp() + 5 * 60
    candle_age_minutes = max(0, int((now.timestamp() - candle_close) / 60))
    if candle_age_minutes > 15:
        raise ValueError("بيانات الشمعة قديمة؛ لا يُرسل تقرير بأسعار غير حديثة")
    oman_close = datetime.fromtimestamp(candle_close, timezone.utc).astimezone(
        __import__("datetime").timezone(__import__("datetime").timedelta(hours=4))
    ).strftime("%Y-%m-%d %H:%M")
    atr = float(snapshot["atr14"] or 0)
    ema20 = float(snapshot["ema20"] or price)
    ema50 = float(snapshot["ema50"] or price)
    ema200 = float(snapshot["ema200"] or price)

    highs = []
    lows = []
    for i in range(2, len(recent) - 2):
        window = recent[i - 2:i + 3]
        if recent[i]["high"] == max(x["high"] for x in window):
            highs.append(float(recent[i]["high"]))
        if recent[i]["low"] == min(x["low"] for x in window):
            lows.append(float(recent[i]["low"]))

    supports = sorted({x for x in lows if x < price}, reverse=True)
    resistances = sorted({x for x in highs if x > price})
    if not supports:
        supports = [min(float(x["low"]) for x in recent)] if recent else []
    if not resistances:
        resistances = [max(float(x["high"]) for x in recent)] if recent else []

    support_text = " | ".join(f"{x:.2f}" for x in supports[:3]) or "غير واضحة حالياً"
    resistance_text = " | ".join(f"{x:.2f}" for x in resistances[:3]) or "غير واضحة حالياً"

    bullish = price > ema200 and ema50 > ema200
    bearish = price < ema200 and ema50 < ema200
    if bullish:
        direction = "صاعد"
        zone_low, zone_high = sorted((ema20 - 0.25 * atr, ema20 + 0.25 * atr))
        watch = f"شراء مراقبة قرب {zone_low:.2f} – {zone_high:.2f} بعد ارتداد وتأكيد شمعة مغلقة"
        condition = "لا يُفعّل الشراء إلا إذا حافظ السعر على الاتجاه الصاعد وظهر تأكيد؛ هذه منطقة مراقبة وليست أمر دخول."
    elif bearish:
        direction = "هابط"
        zone_low, zone_high = sorted((ema20 - 0.25 * atr, ema20 + 0.25 * atr))
        watch = f"بيع مراقبة قرب {zone_low:.2f} – {zone_high:.2f} بعد رفض سعري وتأكيد شمعة مغلقة"
        condition = "لا يُفعّل البيع إلا إذا حافظ السعر على الاتجاه الهابط وظهر تأكيد؛ هذه منطقة مراقبة وليست أمر دخول."
    else:
        direction = "عرضي / غير محسوم"
        watch = (
            f"راقب الدعم {supports[0]:.2f} للبيع/الارتداد والشراء من المقاومة {resistances[0]:.2f}"
            if supports and resistances else "انتظار وضوح الاتجاه وتكوّن مستويات أقوى"
        )
        condition = "لا توجد أفضلية اتجاهية واضحة؛ تجنب الدخول في منتصف النطاق وانتظر تأكيداً."

    rsi = snapshot.get("rsi14")
    candle_time = snapshot.get("candle_at", "غير متاح")
    rsi_text = f"{float(rsi):.1f}" if rsi is not None else "غير متاح"
    return (
        "📊 تقرير الذهب الدوري — XAU/USD\n"
        "الإطار: M5 / M15 / H1 / H4 | التقرير بعد إغلاق شمعة جديدة\n"
        f"إغلاق آخر شمعة: {price:.2f} دولار (XAUS chart OHLC)\n"
        f"وقت الإغلاق بتوقيت عُمان: {oman_close} | عمر البيانات: {candle_age_minutes} دقيقة\n"
        "هذا سعر إغلاق شمعة، وليس سعر XTB اللحظي أو سعر تنفيذ.\n"
        f"الاتجاه: {direction}\n"
        f"الدعم الأقرب: {support_text}\n"
        f"المقاومة الأقرب: {resistance_text}\n"
        f"منطقة المراقبة: {watch}\n"
        f"EMA20: {ema20:.2f} | EMA50: {ema50:.2f} | EMA200: {ema200:.2f} | RSI: {rsi_text}\n"
        f"ملاحظة: {condition}\n"
        "الأسعار والمناطق من XAUS chart OHLC وقد تختلف عن XTB؛ تحقق من Bid/Ask على XTB قبل أي تنفيذ.\n"
        "لا توجد توصية دخول مؤكدة في هذا التقرير؛ إشارات الاستراتيجية الأصلية تصلك برسالة مستقلة عند تحقق شروطها.\n"
        f"وقت الشمعة: {candle_time}\n"
        "تحليل فني احتمالي، وليس ضماناً للربح. تحقق من السعر والسبريد قبل أي قرار."
    )


def queue_market_report(candle_at: str, message: str):
    with closing(_db()) as conn:
        cursor = conn.execute("""
            INSERT OR IGNORE INTO market_report_outbox
            (candle_at, message, created_at) VALUES (?, ?, ?)
        """, (candle_at, message, datetime.now(timezone.utc).isoformat()))
        conn.commit()
        if cursor.rowcount:
            print(f"MARKET_REPORT_QUEUED candle_at={candle_at}", flush=True)
        else:
            print(f"MARKET_REPORT_ALREADY_QUEUED candle_at={candle_at}", flush=True)


def deliver_pending_market_reports(limit: int = 5):
    with closing(_db()) as conn:
        pending = conn.execute("""
            SELECT id, message FROM market_report_outbox
            WHERE sent=0 AND datetime(candle_at) >= datetime('now', '-90 minutes')
            ORDER BY id LIMIT ?
        """, (limit,)).fetchall()
    if pending:
        print(f"MARKET_REPORT_DELIVERY_ATTEMPT count={len(pending)}", flush=True)
    for report_id, message in pending:
        sent, note = telegram_send(message)
        print(f"MARKET_REPORT_DELIVERY report_id={report_id} sent={sent} status={note}", flush=True)
        with closing(_db()) as conn:
            conn.execute("""
                UPDATE market_report_outbox
                SET sent=?, attempts=attempts+1, last_error=?, sent_at=?
                WHERE id=? AND sent=0
            """, (
                int(sent), None if sent else note,
                datetime.now(timezone.utc).isoformat() if sent else None,
                report_id,
            ))
            conn.commit()


def run_engine_once():
    global ENGINE_STATE
    previous_candle = ENGINE_STATE.get("last_candle")
    market_data = fetch_market_data()
    candles = market_data["m5"]
    # Independent GTC-style structure school; it does not vote in the 6-school gate.
    try:
        gtc_candle_at = datetime.fromtimestamp(candles[-2]["timestamp"], timezone.utc).isoformat()
        queue_gtc_structure_signal(market_data, gtc_candle_at)
        deliver_pending_gtc_structure()
    except Exception as exc:
        print(f"GTC_STRUCTURE_LOOP_WARNING {type(exc).__name__}: {str(exc)[:160]}", flush=True)
    try:
        from app.harmonic_ict import analyze as analyze_harmonic
        harmonic_diagnostic = analyze_harmonic(candles)
    except Exception as exc:
        harmonic_diagnostic = {"status": "error", "error": type(exc).__name__}

    snapshot, raw_signal = analyze_mtf(market_data, time.time())
    structure_signal = analyze_structure(market_data, time.time(), snapshot)
    scalp_signal = analyze_scalp(market_data, time.time(), snapshot)
    candidates = [x for x in (raw_signal, structure_signal, scalp_signal) if x]
    # One decision path: disagreement blocks; no strategy may override another.
    sides = {str(x.get("side", "")).upper() for x in candidates}
    if len(sides) > 1:
        print("SIGNAL_FILTERED conflicting analytical directions", flush=True)
        raw_signal = None
    else:
        raw_signal = candidates[0] if candidates else None
    snapshot["unified_candidates"] = len(candidates)
    snapshot["unified_sides"] = sorted(sides)
    confluence_result = None
    if raw_signal:
        confluence_result = analyze_confluence(
            market_data, raw_signal.get("side"), raw_signal.get("entry")
        )
        snapshot["school_confluence"] = confluence_result
        if not confluence_result.get("ok"):
            print(
                "SIGNAL_FILTERED school_confluence "
                f"reason={confluence_result.get('reason')} score={confluence_result.get('score')}",
                flush=True,
            )
            raw_signal = None
        else:
            raw_signal.update({
                "stop_loss": confluence_result["stop_loss"],
                "take_profit_1": confluence_result["tp1"],
                "take_profit": confluence_result["tp2"],
                "take_profit_3": confluence_result["tp3"],
                "confidence": int(round(confluence_result["score"] / 6 * 100)),
                "reason": str(raw_signal.get("reason", "")) +
                    " | تأكيد المدارس: " + ", ".join(confluence_result["aligned"]) +
                    " | TP1 من أقرب دعم/مقاومة؛ " +
                    ("TP2/TP3 من مستويات هيكلية" if confluence_result.get("target_source") == "structure_only"
                     else "TP2/TP3 تشمل امتداد ATR عند نقص المستويات") +
                    " | الوقف بنيوي وبحد أدنى 80 pip",
            })
    # Optional strict gates; missing calendar is explicitly reported.
    from app.pro_filters import confirmation, news_guard, data_quality
    if raw_signal:
        news_ok, news_reason = news_guard()
        confirm_ok, confirm_reason = confirmation(raw_signal, market_data)
        quality = data_quality(snapshot)
        snapshot["pro_filters"] = {"news": news_reason, "confirmation": confirm_reason, "data": quality}
        if not news_ok or quality == "stale" or not confirm_ok:
            print(f"SIGNAL_FILTERED news={news_reason} confirmation={confirm_reason} data={quality}", flush=True)
            raw_signal = None
    # Mandatory unified gate: all evidence belongs to the same candidate.
    if raw_signal:
        side = str(raw_signal.get("side", "")).upper()
        bias = snapshot.get("higher_timeframe_bias") or {}
        harmonic_side = harmonic_diagnostic.get("side")
        harmonic_confirmed = harmonic_diagnostic.get("status") == "confirmed_geometry"
        ict = harmonic_diagnostic.get("ict", {}).get(side, {})
        ict_confirmed = bool(confluence_result and confluence_result.get("votes", {}).get("ICT") == side)
        expected_bias = "BULLISH" if side == "BUY" else "BEARISH"
        opposing_bias = "BEARISH" if side == "BUY" else "BULLISH"
        h1_bias = str(bias.get("h1", "UNAVAILABLE")).upper()
        h4_bias = str(bias.get("h4", "UNAVAILABLE")).upper()
        d1_bias = str(bias.get("d1", "UNAVAILABLE")).upper()
        bias_ok = (h1_bias == expected_bias and
                   h4_bias not in (opposing_bias, "UNAVAILABLE") and
                   d1_bias not in (opposing_bias, "UNAVAILABLE"))
        # No opposing harmonic pattern; require closed-candle ICT evidence.
        # Geometry and price location are evidence, not independent signal producers.
        levels = [float(x[k]) for x in candles[:-1][-48:] for k in ("high", "low")]
        entry = float(raw_signal["entry"])
        atr = float(snapshot.get("atr14") or 0)
        tolerance = max(atr * 0.5, entry * 0.0001)
        level_ok = bool(levels) and any(abs(entry - v) <= tolerance for v in levels)
        gate_ok = bias_ok and ict_confirmed and level_ok and (not harmonic_confirmed or harmonic_side == side)
        snapshot["unified_gate"] = {"bias_ok": bias_ok, "level_ok": level_ok, "ict_ok": ict_confirmed, "harmonic_ok": not harmonic_confirmed or harmonic_side == side}
        if not gate_ok:
            raw_signal = None
    # Add closed-candle pattern evidence without changing signal eligibility.
    if raw_signal:
        try:
            patterns = scan_patterns(candles)
            bullish = ("Bullish", "Hammer-like", "Lower liquidity", "resistance breakout", "Falling Channel")
            bearish = ("Bearish", "Shooting-star-like", "Upper liquidity", "support breakdown", "Rising Channel")
            side = str(raw_signal.get("side", "")).upper()
            evidence = [p for p in patterns if
                        (side == "BUY" and p.startswith(bullish)) or
                        (side == "SELL" and p.startswith(bearish))]
            if evidence:
                raw_signal["reason"] = str(raw_signal.get("reason", "")) + " | نماذج داعمة: " + "، ".join(evidence)
        except (ValueError, TypeError, KeyError, IndexError) as exc:
            print(f"PATTERN_SCAN_WARNING {type(exc).__name__}", flush=True)
    if snapshot["candle_at"] != previous_candle:
        print(
            "MARKET_ENGINE_OK "
            f"candle_source={snapshot['source']} close={snapshot['price']:.3f} "
            f"live_source={snapshot.get('live_price_source')} live_mid={snapshot.get('live_price')} "
            f"live_age_seconds={snapshot.get('live_price_age_seconds')} "
            f"M5={len(market_data['m5'])} M15={len(market_data['m15'])} "
            f"H1={len(market_data['h1'])} H4={len(market_data['h4'])} "
            f"candle_age_seconds={snapshot['candle_age_seconds']}",
            flush=True,
        )
    ENGINE_STATE = {
        "status": "online",
        "message": "محرك التحليل يعمل — بانتظار تحقق شروط الإشارة" if not raw_signal else f"تم رصد إشارة {raw_signal['side']}",
        "source": snapshot["source"],
        "live_price_source": snapshot.get("live_price_source"),
        "live_price": snapshot.get("live_price"),
        "live_price_age_seconds": snapshot.get("live_price_age_seconds"),
        "live_bid": snapshot.get("live_bid"),
        "live_ask": snapshot.get("live_ask"),
        "timeframe": snapshot["timeframe"],
        "price": snapshot["price"],
        "last_candle": snapshot["candle_at"],
        "last_checked": snapshot["checked_at"],
        "harmonic_ict": harmonic_diagnostic,
        "last_error": None,
        "indicators": {k: snapshot.get(k) for k in ("ema20", "ema50", "ema200", "rsi14", "atr14", "quality_score", "higher_timeframe_bias", "setup", "scalp_quality")},
    }

    # Reports are auxiliary: a report formatting/freshness issue must never
    # interrupt signal persistence, trade tracking, or notification delivery.
    report_time = datetime.fromtimestamp(
        int(datetime.now(timezone.utc).timestamp()) // 1800 * 1800, timezone.utc
    ).isoformat()
    try:
        report_message = build_market_report(candles, snapshot)
        queue_market_report(report_time, report_message)
    except Exception as exc:
        print(f"MARKET_REPORT_BUILD_SKIPPED error={type(exc).__name__}: {str(exc)[:180]}", flush=True)
    deliver_pending_market_reports()
    signal = None
    rr = None
    if raw_signal:
        try:
            signal = Signal(**raw_signal)
            rr = validate_signal(signal)
        except (ValidationError, HTTPException, ValueError) as exc:
            entry = float(raw_signal.get("entry") or 0)
            stop = float(raw_signal.get("stop_loss") or 0)
            target = float(raw_signal.get("take_profit") or 0)
            risk = abs(entry - stop)
            reward = abs(target - entry)
            rejected_rr = reward / risk if risk > 0 else 0.0
            print(
                "SIGNAL_REJECTED "
                f"side={raw_signal.get('side')} entry={entry:.5f} "
                f"stop={stop:.5f} target={target:.5f} rr={rejected_rr:.5f} "
                f"reason={type(exc).__name__}: {str(exc)[:180]}",
                flush=True,
            )
            signal = None
            rr = None
    persist_engine_result(
        snapshot["candle_at"], signal, rr, snapshot["source"],
        retry_pending=bool(snapshot.get("entry_pending", False)),
    )
    track_open_trades(candles)
    load_history()
    deliver_pending_notifications()
    deliver_pending_trade_events()


async def engine_loop():
    while True:
        try:
            await asyncio.to_thread(run_engine_once)
        except MarketClosedError as exc:
            # A scheduled market closure is a normal waiting state, not an engine fault.
            was_closed = ENGINE_STATE.get("status") == "market_closed"
            ENGINE_STATE.update({
                "status": "market_closed",
                "message": "سوق الذهب مغلق حالياً — سيعاود البوت التحليل تلقائياً عند افتتاحه",
                "last_error": None,
                "last_checked": datetime.now(timezone.utc).isoformat(),
            })
            if not was_closed:
                print(f"MARKET_CLOSED_WAIT {str(exc)[:180]}", flush=True)
            try:
                await asyncio.to_thread(deliver_pending_notifications)
                await asyncio.to_thread(deliver_pending_market_reports)
                await asyncio.to_thread(deliver_pending_trade_events)
            except Exception:
                pass
        except Exception as exc:
            safe_error = f"{type(exc).__name__}: {str(exc)}"[:300]
            ENGINE_STATE.update({
                "status": "error",
                "message": "تعذر تحديث بيانات الذهب — سيُعاد المحاولة تلقائياً",
                "last_error": safe_error,
                "last_checked": datetime.now(timezone.utc).isoformat(),
            })
            # Render application logs are the source of truth for diagnosing provider failures.
            # Never log request URLs or API credentials.
            print(f"MARKET_ENGINE_ERROR {safe_error}", flush=True)
            # Retry the durable notification queue even while market data is unavailable.
            try:
                await asyncio.to_thread(deliver_pending_notifications)
                await asyncio.to_thread(deliver_pending_market_reports)
                await asyncio.to_thread(deliver_pending_trade_events)
            except Exception:
                pass
        await asyncio.sleep(ENGINE_POLL_SECONDS)


@app.on_event("startup")
async def start_engine():
    global ENGINE_TASK
    webhook_ok, webhook_note = await asyncio.to_thread(configure_telegram_webhook)
    print(f"Telegram webhook setup: {'ok' if webhook_ok else 'failed'} - {webhook_note}")
    ENGINE_TASK = asyncio.create_task(engine_loop())


@app.on_event("shutdown")
async def stop_engine():
    if ENGINE_TASK:
        ENGINE_TASK.cancel()
        try:
            await ENGINE_TASK
        except asyncio.CancelledError:
            pass


def save_signal(item: dict):
    with closing(_db()) as conn:
        conn.execute("""
            INSERT INTO signals
            (symbol, side, entry, stop_loss, take_profit, take_profit_1, timeframe,
             reason, rr, updated, telegram)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            item["symbol"], item["side"], item["entry"], item["stop_loss"],
            item["take_profit"], item.get("take_profit_1"), item["timeframe"], item["reason"],
            item["rr"], item["updated"], int(item["telegram"])
        ))
        conn.commit()


@app.get("/", response_class=HTMLResponse)
def dashboard():
    path = APP_DIR / "dashboard.html"
    if not path.is_file():
        raise HTTPException(500, "ملف لوحة التحكم غير موجود")
    return HTMLResponse(path.read_text(encoding="utf-8"))


@app.get("/api/status")
def status():
    latest = LATEST
    if ENGINE_STATE["status"] != "online":
        latest = {
            "status": "waiting",
            "message": "لا توجد إشارة حديثة؛ بيانات السوق قديمة أو السوق مغلق",
        }
    return {
        "latest": latest,
        "history": HISTORY[:10],
        "mode": "autonomous_signals_only",
        "engine": ENGINE_STATE,
        "notifications_pending": pending_notification_count(),
    }


def pending_notification_count():
    with closing(_db()) as conn:
        row = conn.execute("SELECT COUNT(*) FROM notification_outbox WHERE sent=0").fetchone()
    return int(row[0])


@app.post("/webhook/{token}")
async def tradingview_webhook(token: str, request: Request):
    expected = os.getenv("WEBHOOK_TOKEN", "").strip()
    if not expected or not hmac.compare_digest(token, expected):
        raise HTTPException(401, "Unauthorized")

    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > 16_384:
        raise HTTPException(413, "Payload too large")

    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValueError("JSON object required")
        signal = Signal(**payload)
    except (ValueError, TypeError, ValidationError):
        raise HTTPException(400, "JSON غير صالح أو حقول الإشارة ناقصة أو غير مدعومة")

    rr = validate_signal(signal)
    now = datetime.now(timezone.utc).isoformat()
    side = signal.side.upper()
    sent, note = telegram_send(_signal_message(signal, rr, "TradingView webhook"))
    item = {
        "symbol": signal.symbol.upper().replace("/", ""),
        "side": side, "entry": signal.entry,
        "stop_loss": signal.stop_loss, "take_profit": signal.take_profit,
        "take_profit_1": signal.take_profit_1,
        "timeframe": signal.timeframe, "reason": signal.reason,
        "rr": round(rr, 2), "updated": now, "telegram": sent,
    }
    save_signal(item)
    HISTORY.insert(0, item)
    del HISTORY[MAX_HISTORY:]
    LATEST.clear()
    LATEST.update({"status": "signal", "message": f"{side} XAU/USD", **item})
    return JSONResponse({
        "accepted": True, "telegram_sent": sent,
        "telegram_status": note, "signal": item
    })


@app.get("/health")
def health():
    return {
        "ok": True,
        "service": "Gold AI Assistant",
        "version": "0.6.0",
        "engine": ENGINE_STATE["status"],
        "notifications_pending": pending_notification_count(),
    }

@app.get("/api/gtc/backtest")
def gtc_structure_backtest(cost_points: float = 0.0):
    """Run the independent GTC Structure v2 OHLC backtest; read-only."""
    if not math.isfinite(cost_points) or cost_points < 0:
        raise HTTPException(400, "cost_points must be a finite non-negative number")
    try:
        from app.historical_data import fetch_historical_market_data
        from app.gtc_structure_v2_backtest import run_gtc_backtest
        market_data = fetch_historical_market_data()
        return run_gtc_backtest(market_data, cost_points=cost_points)
    except Exception as exc:
        raise HTTPException(503, f"GTC backtest unavailable: {type(exc).__name__}: {str(exc)[:220]}") from exc
# Read-only test diagnostics; does not alter signal eligibility.
from app.pro_audit import audit as pro_audit, freshness as pro_freshness

@app.get("/api/pro-audit")
def pro_audit_report():
    with closing(_db()) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(
            "SELECT status,entry,stop_loss,take_profit_1,take_profit FROM signals ORDER BY id"
        )]
    result = pro_audit(rows)
    result["engine_status"] = ENGINE_STATE.get("status")
    result["last_candle"] = ENGINE_STATE.get("last_candle")
    result["mode"] = "manual_demo_read_only"
    return result

@app.get("/api/weekly-audit")
def weekly_audit():
    from datetime import timedelta
    since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    with closing(_db()) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(
            "SELECT status,entry,stop_loss,take_profit_1,take_profit FROM signals WHERE updated>=? ORDER BY id",
            (since,)
        )]
    return pro_audit(rows)
