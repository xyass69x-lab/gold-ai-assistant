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
from app.quant_engine import analyze as quant_analyze, run_quant_backtest, run_quant_diagnostics
from app.orderflow_sources import run_free_source_check
from app.strategy_lab import run_three_strategy_backtest
from app.math_flow_m5_m15 import run as run_m15_backtest
from app.strategy_lab_phase2 import run_phase2_grid, run_asian_latest_completed_day, run_asian_week, run_structural_oos_audit
from app.ny_compression import fetch_live_m5_bars, analyze_live as analyze_ny_live, run_research as run_ny_research
from app.fib_supply_demand import run_fib_supply_demand_backtest
from app.amd_ifvg_strategy import run_backtest as run_amd_ifvg_backtest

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
        conn.execute("""CREATE TABLE IF NOT EXISTS source_observations(
            id INTEGER PRIMARY KEY AUTOINCREMENT, sample_key TEXT UNIQUE NOT NULL,
            observed_at TEXT NOT NULL, dukascopy_ticks INTEGER, avg_spread REAL,
            bid_quote_volume REAL, ask_quote_volume REAL, quote_imbalance_pct REAL,
            dukascopy_last_ms INTEGER, ashare_date TEXT, ashare_close REAL,
            ashare_volume REAL, ashare_open_interest REAL,
            dukascopy_status TEXT NOT NULL, ashare_status TEXT NOT NULL)""")
        existing = {row[1] for row in conn.execute("PRAGMA table_info(source_observations)").fetchall()}
        for name, kind in (("tick_pressure_pct", "REAL"), ("delta_proxy", "REAL"),
                           ("liquidity_top_price", "REAL"), ("liquidity_top_size", "REAL")):
            if name not in existing:
                conn.execute(f"ALTER TABLE source_observations ADD COLUMN {name} {kind}")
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


def fetch_adamas_brain_bars(target_bars=20000):
    """Fetch up to target_bars closed M30 candles in <=5000-point historical pages.
    Isolated research fetch; does not alter the live candle cache.
    """
    global COOLDOWN_UNTIL
    if time.time() < COOLDOWN_UNTIL:
        raise RuntimeError(f"Twelve Data rate-limit cooldown: {int(COOLDOWN_UNTIL-time.time())}s remaining")
    if not TWELVE_KEY:
        raise RuntimeError("TWELVE_DATA_API_KEY غير مضبوط في إعدادات Render")

    collected = {}
    end_date = None
    pages = (int(target_bars) + 4999) // 5000
    for page in range(pages):
        params = {
            "symbol": "XAU/USD", "interval": "30min", "outputsize": 5000,
            "timezone": "UTC", "apikey": TWELVE_KEY,
        }
        if end_date:
            params["end_date"] = end_date
        try:
            response = requests.get(API_URL, params=params, timeout=45)
            if response.status_code == 429:
                COOLDOWN_UNTIL = time.time() + 1800
                raise RuntimeError("Twelve Data أعاد 429؛ أوقفنا جلب العينة لمدة 30 دقيقة")
            response.raise_for_status()
            payload = response.json()
        except requests.RequestException as exc:
            raise RuntimeError(f"تعذر جلب صفحة تاريخية {page+1}: {str(exc)[:160]}")
        if payload.get("status") == "error" or "values" not in payload:
            raise RuntimeError("Twelve Data: " + str(payload.get("message", "تعذر توفير التاريخ"))[:160])

        page_timestamps = []
        now = int(time.time())
        for item in payload["values"]:
            try:
                o, h, low, close = [float(item[k]) for k in ("open", "high", "low", "close")]
                if min(o, h, low, close) <= 0 or h < max(o, low, close) or low > min(o, h, close):
                    continue
                ts = parse_time(item["datetime"])
                if ts + 1800 <= now:
                    collected[ts] = {"timestamp": ts, "open": o, "high": h, "low": low, "close": close}
                    page_timestamps.append(ts)
            except (KeyError, TypeError, ValueError):
                continue

        if len(collected) >= target_bars or len(page_timestamps) < 2:
            break
        oldest = min(page_timestamps)
        end_date = datetime.fromtimestamp(oldest - 1800, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        if page + 1 < pages:
            time.sleep(8)  # Keep paged history requests below common per-minute limits.

    bars = [collected[k] for k in sorted(collected)]
    if len(bars) < MIN_BARS:
        raise RuntimeError(f"البيانات التاريخية غير كافية: {len(bars)} شمعة مغلقة")
    return bars[-target_bars:]



def fetch_adamas_timeframe_bars(interval, candle_seconds, target_bars=10000):
    """Fetch authentic closed M15/M5 XAUUSD bars for isolated research."""
    global COOLDOWN_UNTIL
    if interval not in ("15min", "5min") or candle_seconds not in (900, 300):
        raise ValueError("Unsupported ADAMAS lower timeframe")
    if time.time() < COOLDOWN_UNTIL:
        raise RuntimeError(f"Twelve Data rate-limit cooldown: {int(COOLDOWN_UNTIL-time.time())}s remaining")
    if not TWELVE_KEY:
        raise RuntimeError("TWELVE_DATA_API_KEY غير مضبوط في إعدادات Render")
    collected, end_date = {}, None
    for page in range((int(target_bars) + 4999) // 5000):
        params = {"symbol":"XAU/USD", "interval":interval, "outputsize":5000,
                  "timezone":"UTC", "apikey":TWELVE_KEY}
        if end_date:
            params["end_date"] = end_date
        try:
            response = requests.get(API_URL, params=params, timeout=45)
            if response.status_code == 429:
                COOLDOWN_UNTIL = time.time() + 1800
                raise RuntimeError("Twelve Data أعاد 429؛ أوقفنا الجلب 30 دقيقة")
            response.raise_for_status()
            payload = response.json()
        except requests.RequestException as exc:
            raise RuntimeError(f"تعذر جلب {interval}: {str(exc)[:160]}")
        if payload.get("status") == "error" or "values" not in payload:
            raise RuntimeError("Twelve Data: " + str(payload.get("message", "تعذر توفير التاريخ"))[:160])
        page_ts, now = [], int(time.time())
        for item in payload["values"]:
            try:
                o,h,lo,c = [float(item[k]) for k in ("open","high","low","close")]
                ts = parse_time(item["datetime"])
                if min(o,h,lo,c) > 0 and h >= max(o,lo,c) and lo <= min(o,h,c) and ts+candle_seconds <= now:
                    collected[ts] = {"timestamp":ts,"open":o,"high":h,"low":lo,"close":c}
                    page_ts.append(ts)
            except (KeyError, TypeError, ValueError):
                continue
        if len(collected) >= target_bars or len(page_ts) < 2:
            break
        end_date = datetime.fromtimestamp(min(page_ts)-candle_seconds, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        if page + 1 < (int(target_bars) + 4999) // 5000:
            time.sleep(8)
    bars = [collected[k] for k in sorted(collected)]
    if len(bars) < 1000:
        raise RuntimeError(f"بيانات {interval} غير كافية: {len(bars)} شمعة مغلقة")
    return bars[-target_bars:]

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


def analyze(bars, min_score=None, enhanced_confirmation=False):
    min_score = MIN_SCORE if min_score is None else int(min_score)
    closes = [x["close"] for x in bars]
    e20, e50, e200 = ema(closes, 20), ema(closes, 50), ema(closes, 200)
    rs, av = rsi(closes), atr(bars)
    i = len(bars) - 1
    b = bars[i]
    if any(x[i] is None for x in (e20, e50, e200, rs, av)) or av[i] <= 0:
        return None

    prior = bars[max(0, i-20):i]
    prev_high = max(x["high"] for x in prior)
    prev_low = min(x["low"] for x in prior)
    rng = max(1e-9, b["high"] - b["low"])
    body_ratio = abs(b["close"] - b["open"]) / rng
    close_location = (b["close"] - b["low"]) / rng
    upper_wick = (b["high"] - max(b["open"], b["close"])) / rng
    lower_wick = (min(b["open"], b["close"]) - b["low"]) / rng
    candle_pressure = 100 * (2 * close_location - 1)

    returns = [abs(closes[j] - closes[j-1]) for j in range(max(1, i-19), i+1)]
    path = sum(returns) or 1e-9
    efficiency = abs(closes[i] - closes[max(0, i-20)]) / path
    recent_atr = [x for x in av[max(0, i-20):i] if x is not None]
    atr_ratio = av[i] / max(1e-9, sum(recent_atr) / max(1, len(recent_atr)))

    # Independent directional evidence: neither direction requires a perfect EMA stack.
    trend_buy = 0
    trend_sell = 0
    trend_buy += 10 if closes[i] > e200[i] else 0
    trend_buy += 7 if e20[i] > e50[i] else 0
    trend_buy += 5 if e50[i] > e200[i] else 0
    trend_buy += 3 if e200[i] > e200[i-10] else 0
    trend_sell += 10 if closes[i] < e200[i] else 0
    trend_sell += 7 if e20[i] < e50[i] else 0
    trend_sell += 5 if e50[i] < e200[i] else 0
    trend_sell += 3 if e200[i] < e200[i-10] else 0

    sweep_high = b["high"] > prev_high and b["close"] < prev_high
    sweep_low = b["low"] < prev_low and b["close"] > prev_low
    breakout_up = b["close"] > prev_high
    breakout_down = b["close"] < prev_low
    pullback_buy = b["low"] <= e20[i] + .15*av[i] and b["close"] > e20[i]
    pullback_sell = b["high"] >= e20[i] - .15*av[i] and b["close"] < e20[i]
    bullish_candle = b["close"] > b["open"] and close_location >= .60
    bearish_candle = b["close"] < b["open"] and close_location <= .40
    strong_bull = bullish_candle and body_ratio >= .35
    strong_bear = bearish_candle and body_ratio >= .35

    # Enhanced confirmation: candle displacement + decisive close + liquidity rejection.
    candle_displacement = rng >= .75 * av[i] and body_ratio >= .40
    bullish_close_confirm = bullish_candle and close_location >= .68 and candle_displacement
    bearish_close_confirm = bearish_candle and close_location <= .32 and candle_displacement
    bullish_liquidity_reclaim = (
        sweep_low and lower_wick >= .25 and b["close"] > prev_low
        and close_location >= .62 and candle_displacement
    )
    bearish_liquidity_reclaim = (
        sweep_high and upper_wick >= .25 and b["close"] < prev_high
        and close_location <= .38 and candle_displacement
    )
    buy_candle_confirm_points = 8 if bullish_close_confirm else 0
    sell_candle_confirm_points = 8 if bearish_close_confirm else 0
    buy_liquidity_confirm_points = 8 if bullish_liquidity_reclaim else 0
    sell_liquidity_confirm_points = 8 if bearish_liquidity_reclaim else 0

    # RSI is a graded input. Extreme readings can support reversal only when price confirms it.
    rsi_now = rs[i]
    rsi_prev = rs[i-1] if i > 0 and rs[i-1] is not None else rsi_now
    rsi_rising = rsi_now > rsi_prev
    rsi_falling = rsi_now < rsi_prev
    if 50 <= rsi_now <= 70:
        rsi_buy_points = 15
    elif 40 <= rsi_now < 50:
        rsi_buy_points = 11
    elif 30 <= rsi_now < 40:
        rsi_buy_points = 8
    elif rsi_now < 30 and rsi_rising:
        rsi_buy_points = 11
    elif rsi_now < 30:
        rsi_buy_points = 5
    elif 70 < rsi_now <= 80:
        rsi_buy_points = 6
    else:
        rsi_buy_points = 2

    if 30 <= rsi_now <= 50:
        rsi_sell_points = 15
    elif 50 < rsi_now <= 60:
        rsi_sell_points = 11
    elif 60 < rsi_now < 70:
        rsi_sell_points = 8
    elif rsi_now > 70 and rsi_falling:
        rsi_sell_points = 11
    elif rsi_now > 70:
        rsi_sell_points = 5
    elif 20 <= rsi_now < 30:
        rsi_sell_points = 6
    else:
        rsi_sell_points = 2

    # Candle-pressure proxy is based on OHLC location, not exchange aggressor-side data.
    buy_pressure_points = 10 if candle_pressure >= 50 else (7 if candle_pressure >= 20 else (4 if candle_pressure > 0 else 0))
    sell_pressure_points = 10 if candle_pressure <= -50 else (7 if candle_pressure <= -20 else (4 if candle_pressure < 0 else 0))
    buy_structure_points = 20 if breakout_up else (14 if pullback_buy else (12 if sweep_low else 0))
    sell_structure_points = 20 if breakout_down else (14 if pullback_sell else (12 if sweep_high else 0))
    candle_buy_points = 15 if strong_bull else (9 if bullish_candle else 0)
    candle_sell_points = 15 if strong_bear else (9 if bearish_candle else 0)
    efficiency_points = 10 if efficiency >= .50 else (7 if efficiency >= .35 else (4 if efficiency >= .22 else 0))
    volatility_points = 5 if .65 <= atr_ratio <= 2.0 else (2 if atr_ratio <= 2.8 else 0)

    volumes = [x.get("volume") for x in bars]
    valid_volumes = [v for v in volumes[max(0, i-20):i+1] if isinstance(v, (int, float)) and v > 0]
    volume_available = len(valid_volumes) >= 10
    volume_ratio = None
    volume_pressure = None
    if volume_available:
        current_volume = volumes[i] if isinstance(volumes[i], (int, float)) else None
        avg_volume = sum(valid_volumes[:-1] or valid_volumes) / len(valid_volumes[:-1] or valid_volumes)
        if current_volume is not None and avg_volume > 0:
            volume_ratio = current_volume / avg_volume
        signed = []
        for candle in bars[max(0, i-19):i+1]:
            v = candle.get("volume")
            if isinstance(v, (int, float)) and v > 0:
                loc = (candle["close"]-candle["low"]) / max(1e-9, candle["high"]-candle["low"])
                signed.append(v * (2*loc-1))
        total_v = sum(x.get("volume", 0) for x in bars[max(0, i-19):i+1]
                      if isinstance(x.get("volume"), (int, float)) and x.get("volume", 0) > 0)
        if total_v > 0:
            volume_pressure = 100 * sum(signed) / total_v

    buy_score = trend_buy + rsi_buy_points + buy_pressure_points + buy_structure_points + candle_buy_points + efficiency_points + volatility_points
    sell_score = trend_sell + rsi_sell_points + sell_pressure_points + sell_structure_points + candle_sell_points + efficiency_points + volatility_points
    if enhanced_confirmation:
        buy_score += buy_candle_confirm_points + buy_liquidity_confirm_points
        sell_score += sell_candle_confirm_points + sell_liquidity_confirm_points
    buy_score = min(100, buy_score)
    sell_score = min(100, sell_score)

    # Volume evidence is optional and modestly adjusts the directional score only when present.
    if volume_ratio is not None and volume_ratio >= 1.2 and volume_pressure is not None:
        if volume_pressure > 15:
            buy_score = min(100, buy_score + 3)
        elif volume_pressure < -15:
            sell_score = min(100, sell_score + 3)

    if buy_score > sell_score:
        candidate_side, score = "BUY", buy_score
    elif sell_score > buy_score:
        candidate_side, score = "SELL", sell_score
    else:
        candidate_side, score = None, buy_score

    # Require price confirmation, but permit either continuation or a confirmed sweep reversal.
    buy_trigger = (breakout_up or pullback_buy or (sweep_low and bullish_candle))
    sell_trigger = (breakout_down or pullback_sell or (sweep_high and bearish_candle))
    if enhanced_confirmation:
        buy_trigger = (breakout_up or pullback_buy or bullish_liquidity_reclaim) and bullish_close_confirm
        sell_trigger = (breakout_down or pullback_sell or bearish_liquidity_reclaim) and bearish_close_confirm
    buy_ready = buy_score >= min_score and buy_trigger and bullish_candle
    sell_ready = sell_score >= min_score and sell_trigger and bearish_candle
    side = "BUY" if buy_ready and (not sell_ready or buy_score > sell_score) else (
        "SELL" if sell_ready and (not buy_ready or sell_score > buy_score) else None)

    if rsi_now <= 15:
        rsi_context = "تشبع بيع حاد؛ يرفع/يخفض نقاط الاتجاه حسب التأكيد ولا يحظر التوصية"
    elif rsi_now >= 85:
        rsi_context = "تشبع شراء حاد؛ يرفع/يخفض نقاط الاتجاه حسب التأكيد ولا يحظر التوصية"
    elif rsi_now <= 30:
        rsi_context = "تشبع بيع؛ عامل تقييم فقط"
    elif rsi_now >= 70:
        rsi_context = "تشبع شراء؛ عامل تقييم فقط"
    else:
        rsi_context = "طبيعي؛ ضمن التقييم الرياضي"

    factors = {
        "trend": "صاعد جزئياً" if trend_buy > trend_sell else ("هابط جزئياً" if trend_sell > trend_buy else "متوازن"),
        "price_vs_ema200": "فوق" if closes[i] > e200[i] else "تحت",
        "ema20": round(e20[i], 3), "ema50": round(e50[i], 3), "ema200": round(e200[i], 3),
        "rsi": round(rsi_now, 1), "rsi_context": rsi_context,
        "rsi_buy_points": rsi_buy_points, "rsi_sell_points": rsi_sell_points,
        "rsi_policy": "عامل تقييم فقط؛ لا يحظر الدخول منفرداً",
        "momentum": "صاعد" if rsi_rising else ("هابط" if rsi_falling else "محايد"),
        "atr": round(av[i], 3), "volatility_ratio": round(atr_ratio, 2),
        "candle_pressure_proxy": round(candle_pressure, 1),
        "body_ratio": round(body_ratio, 2), "upper_wick_pct": round(upper_wick*100, 1),
        "lower_wick_pct": round(lower_wick*100, 1), "efficiency": round(efficiency, 2),
        "candle_displacement": "متحقق" if candle_displacement else "غير متحقق",
        "bullish_close_confirmation": "نعم" if bullish_close_confirm else "لا",
        "bearish_close_confirmation": "نعم" if bearish_close_confirm else "لا",
        "bullish_liquidity_reclaim": "نعم" if bullish_liquidity_reclaim else "لا",
        "bearish_liquidity_reclaim": "نعم" if bearish_liquidity_reclaim else "لا",
        "enhanced_confirmation_mode": "مفعّل" if enhanced_confirmation else "اختبار أساسي",
        "liquidity_sweep": "سحب سيولة أعلى القمم" if sweep_high else (
            "سحب سيولة أسفل القيعان" if sweep_low else "لا يوجد سحب واضح"),
        "structure": "اختراق صاعد" if breakout_up else ("اختراق هابط" if breakout_down else (
            "ارتداد EMA20 صاعد" if pullback_buy else ("ارتداد EMA20 هابط" if pullback_sell else "لا يوجد تأكيد"))),
        "buy_score": buy_score, "sell_score": sell_score,
        "buy_setup": "مؤكد سعرياً" if buy_trigger and bullish_candle else "ينتظر تأكيداً سعرياً",
        "sell_setup": "مؤكد سعرياً" if sell_trigger and bearish_candle else "ينتظر تأكيداً سعرياً",
        "selected_side": side or "لا يوجد؛ لم تكتمل شروط الجودة",
        "signal_filter": "اجتاز التقييم الرياضي" if side else "ينتظر اكتمال الدرجة والتأكيد السعري",
        "volume_data": "متاحة من المصدر" if volume_available else "غير متاحة؛ ضغط الشمعة بديل تقريبي فقط",
        "relative_volume": round(volume_ratio, 2) if volume_ratio is not None else None,
        "volume_pressure": round(volume_pressure, 1) if volume_pressure is not None else None,
    }
    return {"side": side, "candidate_side": candidate_side, "score": score,
            "buy_score": buy_score, "sell_score": sell_score, "price": closes[i],
            "atr": av[i], "factors": factors,
            "candle_at": datetime.fromtimestamp(b["timestamp"], timezone.utc).isoformat()}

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
    side = "شراء 🟢" if s["side"]=="BUY" else "بيع 🔴"
    f = s["factors"]
    return (f"🧮 {APP_NAME}\n"
        f"استراتيجية: NY COMPRESSION BREAKOUT\n"
        f"━━━━━━━━━━━━━━\n"
        f"الأصل: XAU/USD\nالاتجاه: {side}\nالإطار: M5\n"
        f"الدخول المرجعي: {s['entry']:.3f}\nوقف الخسارة: {s['stop']:.3f}\n"
        f"TP1: {s['tp1']:.3f}\nTP2: {s['tp2']:.3f}\n"
        f"قوة الأدلة الرياضية: {s['score']}/100 (ليست نسبة ربح)\n"
        f"━━━━━━━━━━━━━━\n"
        f"الاتجاه: {f['trend']}\nRSI: {f['rsi']} | الزخم: {f['momentum']}\n"
        f"البنية: {f.get('structure','—')}\nضغط الإغلاق: {f.get('candle_pressure_proxy','—')}%\n"
        f"كفاءة الحركة: {f['efficiency']} | نظام التذبذب: {f['volatility_ratio']}\n"
        f"سحب السيولة: {f.get('liquidity_sweep','غير متاح')}\n"
        f"ضغط الشمعة التقديري: {f.get('candle_pressure_proxy','—')}\n"
        f"المصدر: Twelve Data XAU/USD Spot — OHLC\n"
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



def _backtest_stats(trades, sample_bars, horizon, min_score):
    wins = sum(1 for t in trades if t["outcome"] == "WIN")
    losses = sum(1 for t in trades if t["outcome"] == "LOSS")
    expired = sum(1 for t in trades if t["outcome"] == "EXPIRED")
    decided = wins + losses
    win_rate = (100*wins/decided) if decided else None
    gross_profit = sum(t["r"] for t in trades if t["r"] > 0)
    gross_loss = abs(sum(t["r"] for t in trades if t["r"] < 0))
    pf = gross_profit/gross_loss if gross_loss else (None if gross_profit == 0 else 99.0)
    equity = peak = dd = 0.0
    for t in trades:
        equity += t["r"]
        peak = max(peak, equity)
        dd = max(dd, peak-equity)
    return {"trades":len(trades), "wins":wins, "losses":losses, "expired":expired,
            "win_rate":win_rate, "profit_factor":pf, "net_r":sum(t["r"] for t in trades),
            "max_drawdown_r":dd, "sample_bars":sample_bars, "horizon":horizon,
            "min_score":min_score}



def _completed_htf_candles(m30_bars, end_index, timeframe_seconds, parts_required):
    """Aggregate only fully completed H1/H4 bars from closed M30 candles."""
    grouped = {}
    for bar in m30_bars[:end_index+1]:
        start = (bar["timestamp"] // timeframe_seconds) * timeframe_seconds
        grouped.setdefault(start, []).append(bar)
    result = []
    for start in sorted(grouped):
        parts = sorted(grouped[start], key=lambda x: x["timestamp"])
        if len(parts) != parts_required:
            continue
        expected = [start + 1800*k for k in range(parts_required)]
        if [x["timestamp"] for x in parts] != expected:
            continue
        if parts[-1]["timestamp"] + 1800 != start + timeframe_seconds:
            continue
        result.append({
            "timestamp": start, "open": parts[0]["open"],
            "high": max(x["high"] for x in parts),
            "low": min(x["low"] for x in parts), "close": parts[-1]["close"],
        })
    return result


def _higher_timeframe_bias(m30_bars, end_index):
    """Causal H1/H4 bias: uses only M30 bars closed at end_index."""
    h1 = _completed_htf_candles(m30_bars, end_index, 3600, 2)
    h4 = _completed_htf_candles(m30_bars, end_index, 14400, 8)
    h1_bias = "NEUTRAL"
    h4_bias = "NEUTRAL"
    if len(h1) >= 50:
        closes = [x["close"] for x in h1]
        e20, e50 = ema(closes, 20), ema(closes, 50)
        if closes[-1] > e50[-1] and e20[-1] > e50[-1]:
            h1_bias = "BUY"
        elif closes[-1] < e50[-1] and e20[-1] < e50[-1]:
            h1_bias = "SELL"
    if len(h4) >= 24:
        closes = [x["close"] for x in h4]
        e20 = ema(closes, 20)
        if closes[-1] > e20[-1] and e20[-1] > e20[-4]:
            h4_bias = "BUY"
        elif closes[-1] < e20[-1] and e20[-1] < e20[-4]:
            h4_bias = "SELL"
    return {"H1": h1_bias, "H4": h4_bias}

def _simulate_math_flow_trade(bars, entry_index, side, entry, risk, atr_value, horizon):
    """Simulate live MATH FLOW exits: 50% at TP1, remainder at TP2 or break-even."""
    if side not in ("BUY", "SELL") or risk <= 0 or atr_value <= 0:
        raise ValueError("invalid trade parameters")
    stop = entry-risk if side == "BUY" else entry+risk
    tp1 = entry+1.5*atr_value if side == "BUY" else entry-1.5*atr_value
    tp2 = entry+3.0*atr_value if side == "BUY" else entry-3.0*atr_value
    tp1_hit = False
    last_exit = min(len(bars)-1, entry_index+horizon)
    exit_index = last_exit
    outcome = "EXPIRED"
    outcome_r = None
    for j in range(entry_index, last_exit+1):
        candle = bars[j]
        active_stop = entry if tp1_hit else stop
        if side == "BUY":
            stop_hit = candle["low"] <= active_stop
            tp1_touched = candle["high"] >= tp1
            tp2_touched = candle["high"] >= tp2
        else:
            stop_hit = candle["high"] >= active_stop
            tp1_touched = candle["low"] <= tp1
            tp2_touched = candle["low"] <= tp2
        if stop_hit:
            outcome = "WIN" if tp1_hit else "LOSS"
            outcome_r = 0.6 if tp1_hit else -1.0
            exit_index = j
            break
        if tp2_touched:
            outcome, outcome_r, exit_index = "WIN", 1.8, j
            tp1_hit = True
            break
        if tp1_touched and not tp1_hit:
            tp1_hit = True
    if outcome_r is None:
        close_price = bars[exit_index]["close"]
        move_r = ((close_price-entry)/risk) if side == "BUY" else ((entry-close_price)/risk)
        outcome_r = (0.6 + 0.5*move_r) if tp1_hit else move_r
    return {"r": outcome_r, "outcome": outcome, "tp1_hit": tp1_hit,
            "exit_index": exit_index, "stop": stop, "tp1": tp1, "tp2": tp2}


def run_backtest(bars, horizon=24, min_score=None, enhanced_confirmation=False, mtf_mode="none", regime_filter="all"):
    """Walk-forward M30 test aligned with live 50% TP1 / 50% TP2 / break-even management."""
    threshold = MIN_SCORE if min_score is None else int(min_score)
    trades = []
    excluded_mixed_signals = 0
    i = MIN_BARS
    while i < len(bars) - 1:
        result = analyze(bars[:i+1], min_score=threshold, enhanced_confirmation=enhanced_confirmation)
        if not result or not result.get("side"):
            i += 1
            continue
        side = result["side"]
        # Regime label is causal: it uses only fully closed higher-timeframe candles
        # available at the signal candle, never future bars.
        regime_bias = _higher_timeframe_bias(bars, i)
        if regime_bias["H1"] == regime_bias["H4"] == "BUY":
            regime = "BULLISH"
        elif regime_bias["H1"] == regime_bias["H4"] == "SELL":
            regime = "BEARISH"
        else:
            regime = "MIXED"
        if regime_filter == "directional" and regime == "MIXED":
            excluded_mixed_signals += 1
            i += 1
            continue
        mtf = regime_bias if mtf_mode != "none" else {"H1":"NEUTRAL","H4":"NEUTRAL"}
        if mtf_mode == "H1" and mtf["H1"] != side:
            i += 1
            continue
        if mtf_mode == "H4" and mtf["H4"] != side:
            i += 1
            continue
        if mtf_mode == "both" and (mtf["H1"] != side or mtf["H4"] != side):
            i += 1
            continue
        if mtf_mode == "soft" and mtf["H1"] == ("SELL" if side == "BUY" else "BUY") and mtf["H4"] == ("SELL" if side == "BUY" else "BUY"):
            i += 1
            continue

        entry = bars[i+1]["open"]
        risk = 1.25 * result["atr"]
        if risk <= 0:
            i += 1
            continue
        simulated = _simulate_math_flow_trade(
            bars, i+1, side, entry, risk, result["atr"], horizon
        )
        outcome_r = simulated["r"]
        outcome = simulated["outcome"]
        exit_index = simulated["exit_index"]
        tp1_hit = simulated["tp1_hit"]

        trades.append({"side":side, "score":result["score"], "r":outcome_r,
                       "outcome":outcome, "tp1_hit":tp1_hit, "regime":regime,
                       "entry_at":bars[i+1]["timestamp"]})
        # Non-overlapping trades: one position at a time.
        i = exit_index + 1

    stats = _backtest_stats(trades, len(bars), horizon, threshold)
    stats["enhanced_confirmation"] = enhanced_confirmation
    stats["mtf_mode"] = mtf_mode
    stats["regime_filter"] = regime_filter
    stats["excluded_mixed_signals"] = excluded_mixed_signals
    by_side = {}
    for side in ("BUY", "SELL"):
        side_trades = [t for t in trades if t["side"] == side]
        by_side[side] = _backtest_stats(side_trades, len(bars), horizon, threshold)
    stats["by_side"] = by_side
    stats["by_regime"] = {
        regime: _backtest_stats([t for t in trades if t.get("regime") == regime],
                                len(bars), horizon, threshold)
        for regime in ("BULLISH", "BEARISH")
    }
    stats["by_regime_side"] = {
        regime: {
            side: _backtest_stats([t for t in trades if t.get("regime") == regime and t["side"] == side],
                                  len(bars), horizon, threshold)
            for side in ("BUY", "SELL")
        }
        for regime in ("BULLISH", "BEARISH")
    }
    stats["trade_details"] = trades
    return stats


def analyze(bars, min_score=None, enhanced_confirmation=False):
    """Single live decision path: integrated quantitative engine."""
    return quant_analyze(bars, min_score=MIN_SCORE if min_score is None else int(min_score))


def evaluate_once():
    # Primary live decision path: New York Compression Breakout on M5.
    bars = fetch_live_m5_bars(TWELVE_KEY)
    result = analyze_ny_live(bars)
    last = bars[-1] if bars else {"timestamp": 0, "close": None}
    STATE.update({"status":"running","message":"محرك NY Compression Breakout يعمل على M5",
        "last_check":now_iso(),
        "last_candle":datetime.fromtimestamp(last["timestamp"],timezone.utc).isoformat()
            if last["timestamp"] else None,
        "price":last["close"],"score":result["score"] if result else None,
        "factors":result["factors"] if result else {}})
    if not result or not result.get("side"):
        STATE["message"] = "لا توجد فرصة NY Compression Breakout مستوفية للشروط حالياً"
        return None
    signal = {"side":result["side"],"entry":result["entry"],
        "stop":result["stop"], "tp1":result["tp1"], "tp2":result["tp2"],
        "score":result["score"],"factors":result["factors"],
        "candle_at":datetime.fromtimestamp(result["candle_at"], timezone.utc).isoformat()}
    if store_signal(signal):
        broadcast(format_signal(signal))
        STATE["message"] = "تم إصدار إشارة NY Compression Breakout وإرسالها للمشتركين"
        return signal
    STATE["message"] = "تمت معالجة شمعة NY السابقة؛ لا تكرار للإشارة"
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
        {"command":"backtest","description":"اختبار NY Compression Breakout التاريخي"},
        {"command":"fib_backtest","description":"🧪 FIB TEST — Fibonacci + Supply/Demand"},
        {"command":"amd_ifvg","description":"🧪 AMD–IFVG TEST — Accumulation/Manipulation/Distribution"},
        {"command":"lab2","description":"تجارب المرحلة الثانية للفلاتر والوقف والأهداف"},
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
    """Run the primary New York Compression Breakout research test."""
    try:
        results = run_ny_research()
        def fmt(value, digits=2):
            return f"{value:.{digits}f}" if isinstance(value, (int, float)) else "—"
        def section(label, item):
            return [
                label,
                f"الصفقات {item['trades']} | BUY {item['buy']} / SELL {item['sell']} | نجاح TP {fmt(item['win_rate'],1)}%",
                f"الصافي {item['net_r']:+.2f}R | PF {fmt(item['profit_factor'])} | DD {item['max_drawdown_r']:.2f}R",
                f"TP {item['wins']} | SL {item['losses']} | إغلاق الجلسة {item['session_closes']} | نهاية العينة {item['data_end'] + item['window_end']}",
                ""
            ]
        lines = [
            "🧪 YASS MATH FLOW — NY COMPRESSION BREAKOUT",
            "الاستراتيجية الأساسية | XAU/USD | M5 signal + M1 Bid/Ask execution",
            "قواعد ثابتة: جلسة نيويورك 08:00–17:00 بالتوقيت المحلي مع DST.",
            "ضغط: نطاق آخر 6 شموع M5 لا يتجاوز 1.25×ATR14؛ اختراق بإغلاق خارج النطاق وجسم ≥0.25×ATR.",
            "الدخول أول M1 بعد إغلاق إشارة M5؛ SL=1R وTP=2R؛ صفقة واحدة مفتوحة؛ إغلاق عند 17:00.",
            "إذا لمس الوقف والهدف في شمعة M1 نفسها، يُحتسب الوقف أولاً.",
            ""
        ]
        lines += section("📘 2025 — تدريب يناير إلى أبريل", results["2025_train"])
        lines += section("📗 2025 — اختبار مستقل مايو إلى أغسطس", results["2025_forward"])
        lines += section("📙 2026 — عينة مستقلة يناير إلى أغسطس", results["2026_independent"])
        lines.extend([
            "التنفيذ: شراء على Ask وخروج على Bid؛ بيع على Bid وخروج على Ask. السبريد مضمن من بيانات Bid/Ask.",
            "لا تُضاف عمولة أو انزلاق اصطناعي. البيانات من Dukascopy M1، ومجمعة إلى M5.",
            "تنبيه منهجي: هذه إعادة تثبيت بقواعد معلنة؛ لا تعتبر أرقام الاختبار السابق (+4.3R) نتيجة مؤكدة لهذه النسخة قبل تشغيل هذا الاختبار."
        ])
        reply = "\n".join(lines)
    except Exception as e:
        reply = "تعذر إكمال اختبار NY Compression Breakout: " + str(e)[:220]
    try:
        send(chat_id, reply)
    except Exception:
        pass


def run_asian_day_job(chat_id, target_date=None):
    """Run a selected-date Asian Range test without touching the live signal engine."""
    try:
        bars = fetch_backtest_bars()
        result = run_asian_latest_completed_day(bars, cost_r=0.05, target_date=target_date)
        pf = result["profit_factor"]
        pf_text = f"{pf:.2f}" if pf is not None else "—"
        lines = [
            "🧪 YASS MATH FLOW — اختبار Asian Range ليوم واحد",
            f"اليوم المختبر: {result['date']} (UTC) | شموع M30: {result['bars']}",
            "الإعداد: Base | وقف ATR 1.2 | TP1 1.5R | TP2 2.5R",
            "إغلاق 50% عند TP1 ثم حماية التعادل | تكلفة 0.05R",
            f"الصفقات: {result['trades']} | نجاح TP1: {result['wins']} | خسارة قبل TP1: {result['losses']} | مستبعدة: {result['excluded_no_tp1']}",
            f"صافي النتيجة: {result['net_r']:+.2f}R | PF: {pf_text} | DD: {result['max_drawdown_r']:.2f}R",
            f"شراء: {result['buy']} | بيع: {result['sell']}",
            "",
            "تفاصيل الصفقات:"
        ]
        if result["details"]:
            for n, trade in enumerate(result["details"], 1):
                status = "نجاح TP1" if trade["tp1_hit"] else ("خسارة SL" if trade["outcome"] == "SL" else "لم يصل TP1")
                lines.append(
                    f"{n}) {trade['side']} {trade['entry_time']}–{trade['exit_time']} UTC | "
                    f"{status} | {trade['net_r']:+.2f}R"
                )
        else:
            lines.append("لم تظهر أي إشارة مطابقة للإعداد في هذا اليوم.")
        lines.append("ملاحظة: الاختبار محاكاة OHLC، والصفقات محصورة داخل اليوم المختار. لا يغيّر محرك الإشارات الحي.")
        send(chat_id, "\n".join(lines))
    except Exception as e:
        try:
            send(chat_id, "تعذر إكمال اختبار اليوم الواحد: " + str(e)[:200])
        except Exception:
            pass



def run_asian_week_job(chat_id):
    """Run the fixed prior-week Asian Range research test without touching live signals."""
    try:
        bars = fetch_backtest_bars()
        result = run_asian_week(bars, start_date="2026-12-14", end_date="2026-12-18", cost_r=0.05)
        pf = result["profit_factor"]
        pf_text = f"{pf:.2f}" if pf is not None else "—"
        lines = [
            "🧪 YASS MATH FLOW — اختبار Asian Range لأسبوع كامل",
            "الفترة: 14–18 ديسمبر 2026 (UTC) | M30",
            "الإعداد: Base | وقف ATR 1.2 | TP1 1.5R | TP2 2.5R",
            "إغلاق 50% عند TP1 ثم حماية التعادل | تكلفة 0.05R", "",
            "النتائج اليومية:"
        ]
        for day in result["daily"]:
            day_pf = day["profit_factor"]
            day_pf_text = f"{day_pf:.2f}" if day_pf is not None else "—"
            lines.append(
                f"{day['date']}: {day['trades']} صفقة | TP1 {day['wins']} | "
                f"خسارة قبل TP1 {day['losses']} | صافي {day['net_r']:+.2f}R | PF {day_pf_text}"
            )
            for trade in day["details"]:
                status = "نجاح TP1" if trade["tp1_hit"] else (
                    "خسارة SL" if trade["outcome"] == "SL" else "لم يصل TP1"
                )
                lines.append(
                    f"  • {trade['side']} {trade['entry_time']}–{trade['exit_time']} UTC "
                    f"| {status} | {trade['net_r']:+.2f}R"
                )
        if result["missing_days"]:
            lines.extend(["", "أيام لم تتوفر لها بيانات كاملة: " + ", ".join(result["missing_days"])])
        lines.extend([
            "", f"الإجمالي: {result['trades']} صفقة | نجاح TP1 {result['wins']} | "
            f"خسارة قبل TP1 {result['losses']} | مستبعدة {result['excluded_no_tp1']}",
            f"صافي النتيجة: {result['net_r']:+.2f}R | PF {pf_text} | DD {result['max_drawdown_r']:.2f}R",
            f"شراء {result['buy']} | بيع {result['sell']} | شموع M30 {result['bars_total']}",
            "ملاحظة: محاكاة OHLC، وكل صفقة وخروجها محصوران داخل يوم التداول. لا يغيّر محرك الإشارات الحي."
        ])
        reply = "\n".join(lines)
    except Exception as e:
        reply = "تعذر إكمال اختبار الأسبوع: " + str(e)[:200]
    try:
        send(chat_id, reply)
    except Exception:
        pass




def save_source_observation(result):
    """Save one deduplicated UTC-day research snapshot; never feeds live signals."""
    d = result.get("dukascopy", {})
    a = result.get("ashare", {})
    latest = a.get("latest", {}) if a.get("status") == "ok" else {}
    sample_day = datetime.now(timezone.utc).date().isoformat()
    with closing(db()) as conn:
        cur = conn.execute("""INSERT OR IGNORE INTO source_observations(
            sample_key, observed_at, dukascopy_ticks, avg_spread, bid_quote_volume,
            ask_quote_volume, quote_imbalance_pct, dukascopy_last_ms, ashare_date,
            ashare_close, ashare_volume, ashare_open_interest,
            dukascopy_status, ashare_status, tick_pressure_pct, delta_proxy,
            liquidity_top_price, liquidity_top_size) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
            sample_day, now_iso(),
            d.get("ticks") if d.get("status") == "ok" else None,
            d.get("avg_spread") if d.get("status") == "ok" else None,
            d.get("bid_quote_volume") if d.get("status") == "ok" else None,
            d.get("ask_quote_volume") if d.get("status") == "ok" else None,
            d.get("quote_liquidity_imbalance_pct") if d.get("status") == "ok" else None,
            d.get("last_timestamp_ms") if d.get("status") == "ok" else None,
            latest.get("date"), latest.get("close"), latest.get("volume"),
            latest.get("open_interest"), d.get("status", "error"), a.get("status", "error"),
            d.get("tick_pressure_pct") if d.get("status") == "ok" else None,
            d.get("delta_proxy") if d.get("status") == "ok" else None,
            (d.get("top_liquidity_levels") or [{}])[0].get("price"),
            (d.get("top_liquidity_levels") or [{}])[0].get("total_size")
        ))
        inserted = cur.rowcount == 1
        if not inserted:
            conn.execute("""UPDATE source_observations SET
                observed_at=?, dukascopy_ticks=?, avg_spread=?, bid_quote_volume=?,
                ask_quote_volume=?, quote_imbalance_pct=?, dukascopy_last_ms=?,
                ashare_date=?, ashare_close=?, ashare_volume=?, ashare_open_interest=?,
                dukascopy_status=?, ashare_status=?, tick_pressure_pct=?, delta_proxy=?,
                liquidity_top_price=?, liquidity_top_size=? WHERE sample_key=?""", (
                now_iso(), d.get("ticks") if d.get("status") == "ok" else None,
                d.get("avg_spread") if d.get("status") == "ok" else None,
                d.get("bid_quote_volume") if d.get("status") == "ok" else None,
                d.get("ask_quote_volume") if d.get("status") == "ok" else None,
                d.get("quote_liquidity_imbalance_pct") if d.get("status") == "ok" else None,
                d.get("last_timestamp_ms") if d.get("status") == "ok" else None,
                latest.get("date"), latest.get("close"), latest.get("volume"),
                latest.get("open_interest"), d.get("status", "error"), a.get("status", "error"),
                d.get("tick_pressure_pct") if d.get("status") == "ok" else None,
                d.get("delta_proxy") if d.get("status") == "ok" else None,
                (d.get("top_liquidity_levels") or [{}])[0].get("price"),
                (d.get("top_liquidity_levels") or [{}])[0].get("total_size"), sample_day
            ))
        count = conn.execute("SELECT COUNT(*) FROM source_observations").fetchone()[0]
        conn.commit()
    return inserted, count


def source_history_report():
    with closing(db()) as conn:
        count = conn.execute("SELECT COUNT(*) FROM source_observations").fetchone()[0]
        rows = conn.execute("""SELECT observed_at, quote_imbalance_pct, avg_spread,
            ashare_date, ashare_close, ashare_volume, ashare_open_interest,
            dukascopy_status, ashare_status, tick_pressure_pct, delta_proxy,
            liquidity_top_price, liquidity_top_size FROM source_observations
            ORDER BY id DESC LIMIT 10""").fetchall()
    lines = ["📚 YASS MATH FLOW — سجل عينات المصادر",
             f"عدد الأيام المسجلة: {count}",
             "نبدأ الاختبار من أول عينة؛ وتتحسن موثوقية المقارنة مع تراكم الأيام والظروف المختلفة.", ""]
    if not rows:
        lines.append("لا توجد عينات بعد. أرسل /sources_test لجمع أول عينة.")
    for row in rows:
        stamp, imb, spread, day, close, vol, oi, ds, ass, pressure, delta, liq_price, liq_size = row
        im = f"{imb:+.2f}%" if imb is not None else "—"
        sp = f"{spread:.5f}" if spread is not None else "—"
        pr = f"{pressure:+.1f}%" if pressure is not None else "—"
        de = f"{delta:+.3f}" if delta is not None else "—"
        liq = f"{liq_price:.1f} ({liq_size:.3f})" if liq_price is not None and liq_size is not None else "—"
        lines.append(f"{stamp[:16]} UTC | Dukascopy {ds} | imbalance {im} | pressure {pr} | delta proxy {de} | top liquidity {liq} | spread {sp}")
        if day:
            lines.append(f"A-Share {day} | close {close} | Volume {vol} | OI {oi}")
    lines.extend(["", "سجل بحثي وصفي فقط؛ لا يصدر إشارات ولا يغير BUY/SELL."])
    return "\n".join(lines)

def run_m15_job(chat_id):
    """Run isolated M15-only volume-filtered research backtest."""
    try:
        result = run_m15_backtest()
        lines = [
            "🧪 YASS MATH FLOW — اختبار M15 | Pressure + Liquidity + Delta proxy",
            f"العينة: {result['bars']} شمعة | من {datetime.fromtimestamp(result['first'], timezone.utc):%Y-%m-%d} إلى {datetime.fromtimestamp(result['last'], timezone.utc):%Y-%m-%d} UTC",
            f"فلتر الدلتا: {result['delta_filter']}",
            "ملاحظة: الحجم من شموع Dukascopy؛ الدلتا اتجاهية تقديرية من جسم الشمعة × الحجم النسبي، وليست صفقات منفذة أو CVD.",
            "الدخول من افتتاح الشمعة التالية؛ TP1=1.5R وTP2=2.5R؛ تكلفة 0.06R؛ لا توجد صفقات متداخلة.",
            ""
        ]
        sections = [
            ("full", "العينة الكاملة", "full_buy", "full_sell"),
            ("oos", "خارج العينة — آخر 30%", "oos_buy", "oos_sell"),
        ]
        for key, title, buy_key, sell_key in sections:
            s = result[key]
            pf = f"{s['pf']:.2f}" if s["pf"] is not None else "—"
            wr = f"{s['win_rate']:.1f}%" if s["win_rate"] is not None else "—"
            lines.extend([
                f"【{title}】",
                f"الصفقات {s['trades']} | رابحة {s['wins']} | خاسرة {s['losses']} | Win rate {wr}",
                f"صافي {s['net_r']:+.2f}R | PF {pf} | DD {s['dd']:.2f}R | TP1 {s['tp1']} | TP2 {s['tp2']} | SL {s['sl']} | BE {s['be']}",
                f"إجمالي الربح {s['gross_profit_r']:.2f}R | إجمالي الخسارة {s['gross_loss_r']:.2f}R | متوسط الرابحة {s['avg_win_r']:.2f}R | متوسط الخاسرة {s['avg_loss_r']:.2f}R",
            ])
            for side_key, side_label in ((buy_key, "BUY"), (sell_key, "SELL")):
                q = result[side_key]
                qpf = f"{q['pf']:.2f}" if q["pf"] is not None else "—"
                lines.append(
                    f"{side_label}: {q['trades']} صفقة | رابحة {q['wins']} / خاسرة {q['losses']} | "
                    f"صافي {q['net_r']:+.2f}R | PF {qpf} | DD {q['dd']:.2f}R"
                )
            lines.append("")
        lines.extend([
            "المنهج: " + result["method"],
            "هذا اختبار بحثي تاريخي؛ لا يغيّر YASS PRIME AI ولا يثبت ربحاً مستقبلياً."
        ])
        message = "\n".join(lines)
        if len(message) <= 3900:
            send(chat_id, message)
        else:
            send(chat_id, message[:3900])
            send(chat_id, message[3900:7800])
    except Exception as exc:
        send(chat_id, "تعذر إكمال اختبار M15: " + str(exc)[:300])


def run_free_sources_job(chat_id):
    """Check free external order-flow research feeds; no live strategy changes."""
    try:
        result = run_free_source_check()
        inserted, sample_count = save_source_observation(result)
        d = result["dukascopy"]
        a = result["ashare"]
        lines = [
            "🧪 YASS MATH FLOW — فحص مصادر البيانات المجانية",
            "",
            "1) Dukascopy — XAUUSD Tick / Bid-Ask",
        ]
        if d.get("status") == "ok":
            imbalance = d.get("quote_liquidity_imbalance_pct")
            lines.extend([
                f"الحالة: متصل | عدد التغيرات: {d['ticks']}",
                f"متوسط السبريد: {d['avg_spread']:.5f}",
                f"حجم عروض Bid: {d['bid_quote_volume']:.3f} | Ask: {d['ask_quote_volume']:.3f}",
                f"اختلال عروض Bid/Ask: {imbalance:+.2f}%" if imbalance is not None else "اختلال الحجم: غير متاح",
                f"ضغط الحركة حسب اتجاه تغيّر السعر: {d['tick_pressure_pct']:+.2f}%" if d.get("tick_pressure_pct") is not None else "ضغط الحركة: غير متاح",
                f"دلتا تقديرية موزونة بحجم عروض الأسعار: {d['delta_proxy']:+.3f}",
                "أعلى تجمع سيولة معروض: " + (f"السعر {d['top_liquidity_levels'][0]['price']:.1f} | الحجم {d['top_liquidity_levels'][0]['total_size']:.3f}" if d.get("top_liquidity_levels") else "غير متاح"),
                "تنبيه: الضغط والدلتا مؤشرات تقديرية من اتجاه تغيّر السعر وأحجام عروض Bid/Ask؛ ليست صفقات منفذة أو CVD. مستويات السيولة أحجام معروضة مجمعة وليست سيولة مضمونة.",
            ])
        else:
            lines.append("الحالة: تعذر الجلب — " + str(d.get("error", "غير معروف"))[:350])
        lines.extend(["", "2) A-Share Data API — COMEX Gold Futures (fuGC)"])
        if a.get("status") == "ok":
            latest = a["latest"]
            lines.extend([
                f"الحالة: متصل | عدد الأيام المستلمة: {a['rows']}",
                f"آخر يوم: {latest['date']} | إغلاق العقد: {latest['close']:.2f}",
                f"Volume: {latest['volume']:,.0f} | Open Interest: {latest['open_interest']:,.0f}",
                "التكرار: يومي | الأداة: عقد COMEX GC الآجل، وليست XAUUSD الفوري.",
                "تنبيه: Volume وOpen Interest يوميان؛ لا يمثلان دلتا لحظية أو تدفق أوامر."
            ])
        else:
            lines.append("الحالة: تعذر الجلب — " + str(a.get("error", "غير معروف"))[:350])
        lines.extend([
            "", f"حُفظت عينة اليوم: {'نعم' if inserted else 'لا، مكررة'} | إجمالي الأيام: {sample_count}.",
            "الحالة: فحص مصادر وتجربة مجانية فقط.",
            "لم نستخدم CFTC، ولم نغير استراتيجية الإشارات الحية أو YASS PRIME AI.",
            "لن ندخل هذه البيانات في قرار BUY/SELL حتى نتحقق من اكتمالها وتزامنها وجودتها."
        ])
        send(chat_id, "\n".join(lines))
    except Exception as exc:
        send(chat_id, "تعذر فحص مصادر البيانات: " + str(exc)[:300])



def run_structural_sides_job(chat_id):
    """Compare BUY and SELL separately using the frozen Structural OOS setup."""
    try:
        bars = fetch_backtest_bars()
        result = run_structural_oos_audit(bars, cost_r=0.05)
        lines = [
            "🧪 YASS MATH FLOW — مقارنة BUY وSELL | Structural OOS",
            f"العينة: {result['bars']} شمعة M30 | آخر 30% زمنياً | {result['trades']} صفقة",
            "الإعداد ثابت: Strict | SL ATR 1.2 | TP1 2.0R | TP2 2.5R | تكلفة 0.05R",
            ""
        ]
        for side, label in (("buy_stats", "🟢 BUY"), ("sell_stats", "🔴 SELL")):
            stats = result[side]
            pf = stats["profit_factor"]
            pf_text = f"{pf:.2f}" if pf is not None else "—"
            wr = f"{stats['win_rate']:.1f}%" if stats["win_rate"] is not None else "—"
            lines.extend([
                f"{label}",
                f"الصفقات: {stats['trades']} | TP1 hit: {stats['wins']} | خسارة قبل TP1: {stats['losses']} | وقت/خروج زمني: {stats['time']}",
                f"نسبة الفوز المحسوبة: {wr} | صافي النتيجة: {stats['net_r']:+.2f}R",
                f"PF: {pf_text} | أقصى تراجع: {stats['max_drawdown_r']:.2f}R",
                ""
            ])
        lines.extend([
            f"الإجمالي للتحقق: {result['net_r']:+.2f}R | PF {result['profit_factor']:.2f} | DD {result['max_drawdown_r']:.2f}R",
            "ملاحظة: تقسيم تاريخي وصفي لعينة OOS صغيرة؛ لا يثبت أفضلية مستقبلية ولا يغيّر محرك الإشارات."
        ])
        send(chat_id, "\n".join(lines))
    except Exception as e:
        try:
            send(chat_id, "تعذر إكمال مقارنة BUY/SELL: " + str(e)[:200])
        except Exception:
            pass


def run_structural_audit_job(chat_id):
    """Send the trade-by-trade OOS ledger for the frozen Structural configuration."""
    try:
        bars = fetch_backtest_bars()
        result = run_structural_oos_audit(bars, cost_r=0.05)
        pf = result["profit_factor"]
        pf_text = f"{pf:.2f}" if pf is not None else "—"
        lines = [
            "🧪 YASS MATH FLOW — تشريح صفقات Structural خارج العينة",
            f"العينة: {result['bars']} شمعة M30 | OOS: آخر 30% زمنياً | {len(result['details'])} صفقة",
            "الإعداد المثبت للاختبار: Strict | SL ATR 1.2 | TP1 2.0R | TP2 2.5R | تكلفة 0.05R",
            f"الملخص: {result['net_r']:+.2f}R | PF {pf_text} | DD {result['max_drawdown_r']:.2f}R | BUY {result['buy']} / SELL {result['sell']}",
            "",
            "تفاصيل كل صفقة (الأوقات UTC):"
        ]
        for n, trade in enumerate(result["details"], 1):
            status = "وصل TP1" if trade["tp1_hit"] else trade["exit"]
            lines.append(
                f"{n}) {trade['side']} | {trade['entry_time']} → {trade['exit_time']} | "
                f"دخول {trade['entry']:.2f} | SL {trade['stop']:.2f} | "
                f"TP1 {trade['tp1']:.2f} | TP2 {trade['tp2']:.2f} | "
                f"{status} | {trade['net_r']:+.2f}R | {trade['bars_held']} شمعة"
            )
        lines.extend([
            "",
            "ملاحظة: هذا تدقيق OHLC للإعداد المحدد، وليس توصية تداول. قد تختلف الصفقات عن التقرير السابق إذا تحركت نافذة آخر 5000 شمعة منذ تشغيله."
        ])
        message = "\n".join(lines)
        if len(message) <= 3800:
            send(chat_id, message)
        else:
            send(chat_id, message[:3800])
            send(chat_id, message[3800:])
    except Exception as e:
        try:
            send(chat_id, "تعذر إكمال تشريح Structural: " + str(e)[:200])
        except Exception:
            pass


def run_phase2_job(chat_id):
    """Run isolated research variants; never changes the live signal engine."""
    try:
        bars = fetch_backtest_bars()
        results = run_phase2_grid(bars, cost_r=0.05)
        lines = [
            "🧪 YASS MATH FLOW — المرحلة الثانية / تجارب مستقلة",
            f"العينة: {len(bars)} شمعة M30 | تدريب زمني 70% / خارج العينة 30%",
            "الاختبارات: فلتر أساسي/تأكيد أقوى × وقف baseline/ATR 1.2/ATR 1.5 × TP1 عند 1R/1.5R/2R.",
            "TP2 ثابت عند 2.5R | إغلاق 50% عند TP1 ثم حماية التعادل | تكلفة 0.05R.",
            "أفضل 3 إعدادات لكل استراتيجية حسب صافي R خارج العينة:",
            ""
        ]
        for key in ("structural", "asian", "vwap_ema"):
            item = results[key]
            lines.append(item["name"])
            for rank, variant in enumerate(item["variants"][:3], 1):
                full, oos = variant["full"], variant["out_of_sample"]
                pf = oos["profit_factor"]
                pf_text = f"{pf:.2f}" if pf is not None else "—"
                lines.append(
                    f"{rank}) فلتر {variant['filter']} | SL {variant['stop']} | TP1 {variant['tp1_r']:.1f}R "
                    f"— OOS: {oos['trades']} صفقة، نجاح {oos['wins']}، خسارة {oos['losses']}، "
                    f"مستبعد {oos['excluded_no_tp1']}، صافي {oos['net_r']:+.2f}R، PF {pf_text}، "
                    f"DD {oos['max_drawdown_r']:.2f}R | كامل: {full['net_r']:+.2f}R"
                )
            lines.append("")
        lines.append("تنبيه: نتائج بحثية OHLC وليست اعتماداً للتداول. إعدادات OOS ذات العينات الصغيرة لا تعد دليلاً كافياً. محرك الإشارات الحي لم يتغير.")
        send(chat_id, "\n".join(lines))
    except Exception as e:
        try:
            send(chat_id, "تعذر إكمال المرحلة الثانية: " + str(e)[:180])
        except Exception:
            pass



def run_fib_supply_demand_job(chat_id):
    """Run isolated FIB TEST on the existing YASS MATH FLOW Telegram bot."""
    try:
        history_bars = fetch_backtest_bars()
        result = run_fib_supply_demand_backtest(history_bars, cost_r=0.05)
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
            "🧪 FIB TEST — YASS MATH FLOW",
            "Fibonacci + Supply/Demand + Anchored VWAP | XAU/USD M30",
            f"العينة: {result['bars']} شمعة مغلقة | {result['start']} إلى {result['end']}",
            f"تقسيم زمني 70% تدريب / 30% اختبار مستقل | بداية OOS: {result['split_date']}",
            "القواعد: Pivot مؤكد 3+3 | اندفاع ≥ 2.5 ATR | تصحيح Fib 0.50–0.786.",
            "تداخل نطاق Fib مع Order Block (آخر شمعة معاكسة) + إغلاق تأكيدي + AVWAP محسوب من بداية الحركة.",
            "الدخول افتتاح الشمعة التالية | SL خلف أصل الحركة/0.786 بهامش 0.15 ATR.",
            "TP1 1.5R (50%) ثم نقل الوقف للتعادل | TP2 2.5R | أفق 48 شمعة | تكلفة مفترضة 0.05R.",
            "",
            "النتائج:",
            "كامل العينة: " + fmt(result["full"]),
            "التدريب 70%: " + fmt(result["train"]),
            "خارج العينة 30%: " + fmt(result["out_of_sample"]),
            "",
            "منهجية الاختبار:",
            "• Pivot لا يُستخدم إلا بعد إغلاق 3 شموع تأكيد؛ الدخول بعد إغلاق شمعة التأكيد.",
            "• عند غياب الحجم يستخدم AVWAP متوسط السعر النموذجي بوزن متساوٍ كبديل تقريبي.",
            "• إذا لمس الوقف والهدف في الشمعة نفسها، تُحسب أولوية الوقف.",
            "• اختبار بحثي مستقل؛ لا يغيّر إشارات أو شروط محرك MATH FLOW الحي.",
            "• لا يشمل سبريد/انزلاق تاريخي فعلي أو فلتر أخبار/تدفقات مؤسسية."
        ]
        send(chat_id, "\n".join(lines))
    except Exception as e:
        try:
            send(chat_id, "🧪 FIB TEST — تعذر إكمال الاختبار: " + str(e)[:200])
        except Exception:
            pass


def run_amd_ifvg_job(chat_id):
    """Run isolated AMD + IFVG research backtest; never feeds the live signal engine."""
    try:
        bars = fetch_backtest_bars()
        result = run_amd_ifvg_backtest(bars, config={"cost_r": 0.05})
        def fmt(section):
            pf = section["profit_factor"]
            pf_text = f"{pf:.2f}" if pf is not None and pf != float("inf") else ("∞" if pf == float("inf") else "—")
            return (
                f"{section['trades']} صفقة | TP1 {section['tp1_hits']} | "
                f"صافي {section['net_r']:+.2f}R | PF {pf_text} | "
                f"DD {section['max_drawdown_r']:.2f}R | "
                f"BUY {section['buy']} / SELL {section['sell']}"
            )
        full = result["full"]
        train = result["train"]
        oos = result["out_of_sample"]
        lines = [
            "🧪 AMD–IFVG TEST — YASS MATH FLOW",
            "Accumulation → Manipulation → IFVG inversion → Retest → Distribution | XAU/USD M30",
            f"العينة: {len(bars)} شمعة مغلقة | تقسيم زمني 70% تدريب / 30% اختبار مستقل",
            f"التكلفة المفترضة: {result['cost_r']:.2f}R | TP1 {1.5:.1f}R (50%) ثم التعادل | TP2 {2.5:.1f}R",
            "القواعد: نطاق تجميع 12 شمعة مضغوط ≤2.5 ATR؛ سحب سيولة وإغلاق عائد داخل النطاق؛ FVG معكوسة؛ إغلاق اختراق ثم إعادة اختبار؛ شمعة توزيع تأكيدية.",
            "الدخول بافتتاح الشمعة التالية بعد اكتمال المراحل؛ وقف خلف ذيل سحب السيولة بهامش 0.20 ATR؛ أفق الصفقة 24 شمعة.",
            "",
            "النتائج:",
            "كامل العينة: " + fmt(full),
            "التدريب 70%: " + fmt(train),
            "خارج العينة 30%: " + fmt(oos),
            "",
            "BUY كامل العينة: " + fmt(result["by_side"]["BUY"]),
            "SELL كامل العينة: " + fmt(result["by_side"]["SELL"]),
            "",
            "ملاحظات المنهجية:",
            "• كل الشموع مغلقة؛ لا تُستخدم بيانات مستقبلية لتأكيد المراحل.",
            "• درجة الثقة تقدير تلاقي عوامل وليست احتمال ربح معايراً.",
            "• اختبار OHLC بحثي؛ لا يتضمن سبريد/انزلاق تاريخي فعلي أو بيانات تدفق أوامر مؤسسية.",
            "• استراتيجية اختبار مستقلة؛ لا تغيّر إشارات أو شروط محرك MATH FLOW الحي."
        ]
        send(chat_id, "\\n".join(lines))
    except Exception as e:
        try:
            send(chat_id, "🧪 AMD–IFVG TEST — تعذر إكمال الاختبار: " + str(e)[:200])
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
            "/backtest — اختبار NY Compression Breakout التاريخي\n"
            "/fib_backtest — 🧪 FIB TEST: Fibonacci + Supply/Demand + AVWAP\n"
            "/amd_ifvg — 🧪 AMD–IFVG TEST: Accumulation/Manipulation/IFVG/Distribution\n"            "/fib_backtest — 🧪 FIB TEST: Fibonacci + Supply/Demand + AVWAP\n"
            "/m15 — اختبار M15 فقط مع فلتر الحجم/الدلتا التقديرية\n"
            "/lab2 — تجارب المرحلة الثانية (فلاتر/وقف/أهداف)\n"
            "/sources_test — فحص Dukascopy وA-Share المجانية\n"
            "/sources_history — عرض سجل عينات المصادر\n"
            "/structural_detail — تفاصيل صفقات Structural خارج العينة\n"
            "/structural_sides — مقارنة BUY وSELL منفصلين لنفس الإعداد\n"
            "/asian_day YYYY-MM-DD — اختبار Asian Range على تاريخ محدد\n"
            "/asian_week — اختبار أسبوع 14–18 ديسمبر 2026\n"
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
    elif cmd == "/m15":
        background_tasks.add_task(run_m15_job, chat_id)
        reply = "بدأ اختبار M15 فقط مع فلتر الحجم/الدلتا التقديرية 🧪\\nسأرسل نتائج الربح والخسارة وBUY/SELL للعينة الكاملة وخارج العينة."
    elif cmd == "/backtest":
        background_tasks.add_task(run_backtest_job, chat_id)
        reply = "بدأ الاختبار التاريخي الموسع الآن 🧪\nسأرسل التقرير هنا فور اكتماله."
    elif cmd == "/amd_ifvg":
        background_tasks.add_task(run_amd_ifvg_job, chat_id)
        reply = "🧪 AMD–IFVG TEST — بدأ اختبار Accumulation + Manipulation + IFVG + Retest + Distribution على XAU/USD M30. سأرسل تقرير التدريب وOOS ومقارنة BUY/SELL. محرك MATH FLOW الحي لم يتغير."
    elif cmd == "/fib_backtest":
        background_tasks.add_task(run_fib_supply_demand_job, chat_id)
        reply = "🧪 FIB TEST — بدأ اختبار Fibonacci + Supply/Demand + AVWAP على XAU/USD M30. سأرسل تقرير التدريب والاختبار المستقل هنا. محرك الإشارات الحالي لم يتغير."
    elif cmd == "/asian_day":
        parts = text.split()
        if len(parts) == 1:
            background_tasks.add_task(run_asian_day_job, chat_id)
            reply = "بدأ اختبار Asian Range على آخر يوم تداول مكتمل 🧪\nسأرسل عدد الصفقات والنتائج وتفاصيل كل صفقة هنا."
        elif len(parts) == 2:
            import re
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[1]):
                reply = "صيغة التاريخ غير صحيحة. استخدم: /asian_day 2026-12-22"
            else:
                background_tasks.add_task(run_asian_day_job, chat_id, parts[1])
                reply = f"بدأ اختبار Asian Range للتاريخ {parts[1]} (UTC) 🧪\nسأرسل التقرير عند اكتماله."
        else:
            reply = "استخدم: /asian_day أو /asian_day YYYY-MM-DD"
    elif cmd == "/asian_week":
        background_tasks.add_task(run_asian_week_job, chat_id)
        reply = "بدأ اختبار Asian Range للأسبوع 14–18 ديسمبر 2026 🧪\nسأرسل النتائج اليومية والإجمالية عند اكتماله."
    elif cmd == "/sources_test":
        background_tasks.add_task(run_free_sources_job, chat_id)
        reply = "بدأ فحص Dukascopy وA-Share بالبيانات المجانية المتاحة 🧪\nسيتم حفظ عينة واحدة يومياً للبحث فقط، دون تغيير المحرك الحي."
    elif cmd == "/sources_history":
        reply = source_history_report()
    elif cmd == "/structural_detail":
        background_tasks.add_task(run_structural_audit_job, chat_id)
        reply = "بدأ تدقيق صفقات Structural خارج العينة بالإعداد المثبت 🧪\nسأرسل تفاصيل الدخول والخروج لكل صفقة. المحرك الحي لم يتغير."
    elif cmd == "/structural_sides":
        background_tasks.add_task(run_structural_sides_job, chat_id)
        reply = "بدأت مقارنة BUY وSELL منفصلين على نفس عينة OOS والإعداد المثبت 🧪\nسأرسل الإحصاءات لكل اتجاه. لم يتغير المحرك الحي."
    elif cmd == "/lab2":
        background_tasks.add_task(run_phase2_job, chat_id)
        reply = "بدأت تجارب المرحلة الثانية المستقلة 🧪\nسأرسل أفضل الإعدادات ونتائج خارج العينة عند اكتمالها. المحرك الحي لم يتغير."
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
