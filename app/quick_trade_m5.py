"""Independent M5 quick-trade signal stream for YASS PRIME AI.

Uses the exact tested M5 setup: M5 structural retest + M5 and last-closed
M30 EMA20/EMA50 alignment; fixed $12 stop; three equal portions at $6/$9/$12.
Signals are informational/manual only; this module never places broker orders.
"""
import asyncio
from contextlib import closing
from datetime import datetime, timezone

from app import structural_live as structural

core = structural.core
POLL_SECONDS = 60
SL_DISTANCE = 12.0
TARGET_DISTANCES = (6.0, 9.0, 12.0)
MAX_HOLD_BARS = 24
STRATEGY_LABEL = "⚡ صفقة سريعة — M5 BREAKOUT/RETEST"


def _db_init():
    with closing(core.db()) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS quick_m5_trades (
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


def _fetch_live_m5_bars():
    """Use Twelve Data first; fail over to BiQuote when the primary feed fails."""
    if core.TWELVE_KEY:
        try:
            response = core.requests.get(core.API_URL, params={
                "symbol": "XAU/USD", "interval": "5min", "outputsize": 500,
                "timezone": "UTC", "apikey": core.TWELVE_KEY,
            }, timeout=20)
            response.raise_for_status()
            payload = response.json()
            if payload.get("status") == "error" or "values" not in payload:
                raise RuntimeError("Twelve Data M5: " + str(payload.get("message", "بيانات غير متاحة"))[:160])
            now = int(core.time.time())
            rows = {}
            for item in payload["values"]:
                try:
                    op, hi, lo, cl = [float(item[k]) for k in ("open", "high", "low", "close")]
                    ts = core.parse_time(item["datetime"])
                    if min(op, hi, lo, cl) <= 0 or hi < max(op, lo, cl) or lo > min(op, hi, cl):
                        continue
                    rows[ts] = {"timestamp": ts, "open": op, "high": hi, "low": lo, "close": cl}
                except (KeyError, TypeError, ValueError):
                    continue
            ordered = [rows[k] for k in sorted(rows)]
            closed = [b for b in ordered if b["timestamp"] + 300 <= now]
            current = next((b for b in reversed(ordered)
                            if b["timestamp"] <= now < b["timestamp"] + 300), None)
            if len(closed) < core.MIN_BARS or current is None:
                raise RuntimeError(f"Twelve Data M5 incomplete: {len(closed)} closed bars/current={current is not None}")
            return closed, current
        except Exception as primary_error:
            print(f"Quick M5 primary feed unavailable; trying BiQuote: {str(primary_error)[:180]}")
    from app.biquote_feed import fetch_closed_and_current
    closed, current = fetch_closed_and_current("5min")
    print(f"Quick M5 feed source: BiQuote fallback ({len(closed)} closed bars)")
    return closed, current

def _open_trade():
    with closing(core.db()) as conn:
        return conn.execute("""SELECT id, signal_candle, entry_candle_ts, side, entry, stop,
            tp1, tp2, tp3, tp1_hit, tp2_hit, tp3_hit, last_checked_ts
            FROM quick_m5_trades WHERE status='OPEN' ORDER BY id DESC LIMIT 1""").fetchone()


def _monitor_open_trade(closed_bars):
    row = _open_trade()
    if not row:
        return False
    (trade_id, signal_candle, entry_ts, side, entry, stop, tp1, tp2, tp3,
     hit1, hit2, hit3, last_checked_ts) = row
    hits = [bool(hit1), bool(hit2), bool(hit3)]
    for bar in closed_bars:
        if bar["timestamp"] < entry_ts or bar["timestamp"] <= last_checked_ts:
            continue
        stop_hit = bar["low"] <= stop if side == "BUY" else bar["high"] >= stop
        touched = [
            bar["high"] >= tp1 if side == "BUY" else bar["low"] <= tp1,
            bar["high"] >= tp2 if side == "BUY" else bar["low"] <= tp2,
            bar["high"] >= tp3 if side == "BUY" else bar["low"] <= tp3,
        ]
        if stop_hit:
            with closing(core.db()) as conn:
                conn.execute("""UPDATE quick_m5_trades SET status='STOPPED',
                    last_checked_ts=?, closed_at=? WHERE id=?""",
                    (bar["timestamp"], core.now_iso(), trade_id))
                conn.commit()
            achieved = ", ".join(f"TP{i+1}" for i, yes in enumerate(hits) if yes) or "لا يوجد"
            core.broadcast(
                f"🛑 {STRATEGY_LABEL}\nتم ضرب وقف الخسارة — {side}\n"
                f"الدخول: {entry:.3f} | SL: {stop:.3f} (-12$)\n"
                f"الأهداف المحققة سابقاً: {achieved}\n"
                "التنفيذ يدوي؛ تحقق من صفقتك في Exness."
            )
            return True
        newly_hit = []
        for i, yes in enumerate(touched):
            if yes and not hits[i]:
                hits[i] = True
                newly_hit.append(i)
        if newly_hit:
            with closing(core.db()) as conn:
                conn.execute("""UPDATE quick_m5_trades SET tp1_hit=?, tp2_hit=?, tp3_hit=?,
                    last_checked_ts=? WHERE id=?""",
                    (int(hits[0]), int(hits[1]), int(hits[2]), bar["timestamp"], trade_id))
                conn.commit()
            for i in newly_hit:
                core.broadcast(
                    f"🎯 {STRATEGY_LABEL}\nتحقق TP{i+1} — {side}\n"
                    f"الدخول: {entry:.3f} | الهدف: {(tp1, tp2, tp3)[i]:.3f}\n"
                    "أغلق ثلث حجم الصفقة عند الهدف؛ الوقف يبقى ثابتاً."
                )
        if all(hits):
            with closing(core.db()) as conn:
                conn.execute("""UPDATE quick_m5_trades SET status='TP3_DONE',
                    last_checked_ts=?, closed_at=? WHERE id=?""",
                    (bar["timestamp"], core.now_iso(), trade_id))
                conn.commit()
            return True
        if not newly_hit:
            with closing(core.db()) as conn:
                conn.execute("UPDATE quick_m5_trades SET last_checked_ts=? WHERE id=?",
                             (bar["timestamp"], trade_id))
                conn.commit()
        bars_held = (bar["timestamp"] - entry_ts) // 300
        if bars_held >= MAX_HOLD_BARS - 1:
            remaining = 3 - sum(hits)
            with closing(core.db()) as conn:
                conn.execute("""UPDATE quick_m5_trades SET status='TIME_EXIT',
                    last_checked_ts=?, closed_at=? WHERE id=?""",
                    (bar["timestamp"], core.now_iso(), trade_id))
                conn.commit()
            core.broadcast(
                f"⏳ {STRATEGY_LABEL}\nانتهاء مدة الصفقة بعد 24 شمعة M5.\n"
                f"الاتجاه: {side} | إغلاق الجزء المتبقي: {remaining}/3 "
                f"عند إغلاق الشمعة {bar['close']:.3f}.\n"
                "التنفيذ يدوي؛ تحقق من صفقتك في Exness."
            )
            return True
        last_checked_ts = bar["timestamp"]
    return True


def evaluate_once():
    closed, current = _fetch_live_m5_bars()
    if _open_trade():
        _monitor_open_trade(closed)
        # Do not re-enter on a signal candle that may have formed while this
        # quick trade was open; wait for the next newly closed M5 candle.
        return None

    # The signal is the latest closed M5 candle; the next M5 candle's open
    # is the reference entry, matching the backtest's next-candle rule.
    bars = closed + [current]
    detected = structural._m5_setup_signals(bars)
    if len(detected) < 2:
        return None
    signal = detected[-2]
    if not signal:
        return None
    signal_bar = closed[-1]
    signal_key = datetime.fromtimestamp(signal_bar["timestamp"], timezone.utc).isoformat()
    side = signal["side"]
    entry = float(current["open"])
    stop = entry - SL_DISTANCE if side == "BUY" else entry + SL_DISTANCE
    targets = ([entry + d for d in TARGET_DISTANCES] if side == "BUY"
               else [entry - d for d in TARGET_DISTANCES])
    with closing(core.db()) as conn:
        cur = conn.execute("""INSERT OR IGNORE INTO quick_m5_trades
            (signal_candle, entry_candle_ts, side, entry, stop, tp1, tp2, tp3, created_at)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (signal_key, current["timestamp"], side, entry, stop, *targets, core.now_iso()))
        conn.commit()
        inserted = cur.rowcount == 1
    if not inserted:
        return None
    side_ar = "شراء 🟢 BUY" if side == "BUY" else "بيع 🔴 SELL"
    core.broadcast(
        f"🚨 {STRATEGY_LABEL}\n━━━━━━━━━━━━━━━━━━\n"
        f"الأصل: XAU/USD | الإطار: M5\n"
        f"فلتر الاتجاه: M30 EMA20/EMA50 + توافق M5 EMA20/EMA50\n"
        f"الاتجاه: {side_ar}\nالدخول المرجعي: {entry:.3f}\n"
        f"وقف الخسارة: {stop:.3f} (12$ ثابت)\n"
        f"TP1: {targets[0]:.3f} (+6$) — ثلث الصفقة\n"
        f"TP2: {targets[1]:.3f} (+9$) — ثلث الصفقة\n"
        f"TP3: {targets[2]:.3f} (+12$) — ثلث الصفقة\n"
        "المدة القصوى: 24 شمعة M5 (ساعتان). الوقف ثابت.\n"
        "⚠️ إشارة منفصلة عن STRUCTURAL M30؛ التنفيذ يدوي ولا يرسل البوت أوامر للوسيط."
    )
    return {"side": side, "entry": entry, "stop": stop, "targets": targets}


async def quick_trade_loop():
    await asyncio.sleep(10)
    while True:
        try:
            await asyncio.to_thread(evaluate_once)
        except Exception as exc:
            # Keep this independent: an M5 feed issue must never stop M30 signals.
            print(f"Quick M5 signal loop: {str(exc)[:220]}")
        await asyncio.sleep(POLL_SECONDS)


@core.app.on_event("startup")
async def start_quick_trade_m5():
    _db_init()
    asyncio.create_task(quick_trade_loop())
