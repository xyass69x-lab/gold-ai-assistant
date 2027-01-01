"""ASIA SNIPER Experimental: approximate liquidity-sweep/MSS/retest model.
Runs independently inside the existing FastAPI/Telegram engine. No broker execution.
"""
import asyncio
from contextlib import closing
from datetime import datetime, timezone

from app import math_flow as core

NAME = "ASIA SNIPER Experimental (قواعد تقريبية)"
SL = 10.0
_ENABLED = False
_LAST = {"M5": None, "M30": None}
_DB_READY = False


def _init_db():
    global _DB_READY
    if _DB_READY:
        return
    with closing(core.db()) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS asia_settings
                     (key TEXT PRIMARY KEY, value TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS asia_trades (
          id INTEGER PRIMARY KEY AUTOINCREMENT, tf TEXT NOT NULL,
          signal_ts INTEGER NOT NULL, side TEXT NOT NULL, entry REAL NOT NULL,
          stop REAL NOT NULL, tp1 REAL NOT NULL, tp2 REAL, tp3 REAL,
          status TEXT NOT NULL DEFAULT 'OPEN', outcome TEXT,
          UNIQUE(tf, signal_ts))""")
        row = c.execute("SELECT value FROM asia_settings WHERE key='enabled'").fetchone()
        global _ENABLED
        _ENABLED = bool(row and row[0] == "1")
        c.commit()
    _DB_READY = True


def _set_enabled(value):
    global _ENABLED
    _init_db()
    _ENABLED = bool(value)
    with closing(core.db()) as c:
        c.execute("INSERT OR REPLACE INTO asia_settings(key,value) VALUES('enabled',?)",
                  ("1" if _ENABLED else "0",))
        c.commit()


def _targets(bars, side, entry):
    # Only confirmed swing levels from bars strictly before the signal candle.
    levels = []
    for i in range(2, len(bars)-2):
        b = bars[i]
        if b["high"] > bars[i-1]["high"] and b["high"] > bars[i-2]["high"] and b["high"] >= bars[i+1]["high"] and b["high"] >= bars[i+2]["high"]:
            if side == "BUY" and b["high"] > entry:
                levels.append(b["high"])
        if b["low"] < bars[i-1]["low"] and b["low"] < bars[i-2]["low"] and b["low"] <= bars[i+1]["low"] and b["low"] <= bars[i+2]["low"]:
            if side == "SELL" and b["low"] < entry:
                levels.append(b["low"])
    vals = sorted(set(levels), reverse=(side == "SELL"))
    # Distinct structural levels only; a trade may have fewer than three targets.
    return vals[:3]


def _detect(bars):
    if len(bars) < 35:
        return None
    i = len(bars)-1
    b = bars[i]
    prior = bars[i-22:i-2]
    hi = max(x["high"] for x in prior)
    lo = min(x["low"] for x in prior)
    side = None
    # Sweep and reclaim followed by a simple MSS proxy within the last 8 bars.
    if b["low"] < lo and b["close"] > lo:
        swing = max(x["high"] for x in bars[i-8:i])
        if b["close"] > swing:
            side = "BUY"
    if b["high"] > hi and b["close"] < hi:
        swing = min(x["low"] for x in bars[i-8:i])
        if b["close"] < swing:
            side = "SELL"
    if not side:
        # Alternate approximate pattern: sweep in recent bars, then MSS now.
        for j in range(max(22, i-8), i):
            window = bars[j-22:j-2]
            if len(window) < 20:
                continue
            ph, pl = max(x["high"] for x in window), min(x["low"] for x in window)
            if side is None and bars[j]["low"] < pl and bars[j]["close"] > pl and b["close"] > max(x["high"] for x in bars[j:i]):
                side = "BUY"
            elif side is None and bars[j]["high"] > ph and bars[j]["close"] < ph and b["close"] < min(x["low"] for x in bars[j:i]):
                side = "SELL"
    if not side:
        return None
    entry = b["close"]
    tps = _targets(bars[:-1], side, entry)
    if not tps:
        return None
    return {"side": side, "entry": entry,
            "stop": entry-SL if side == "BUY" else entry+SL,
            "targets": tps, "ts": b["timestamp"]}


def _m5_bars():
    if not core.TWELVE_KEY:
        raise RuntimeError("مفتاح Twelve Data الحالي غير متاح")
    r = core.requests.get(core.API_URL, params={"symbol":"XAU/USD","interval":"5min",
        "outputsize":500,"timezone":"UTC","apikey":core.TWELVE_KEY}, timeout=20)
    if r.status_code == 429:
        raise RuntimeError("Twelve Data rate limit (429)")
    r.raise_for_status()
    p = r.json()
    if "values" not in p:
        raise RuntimeError(str(p.get("message","M5 data unavailable"))[:160])
    now = int(core.time.time())
    rows = []
    for x in p["values"]:
        try:
            ts = core.parse_time(x["datetime"])
            if ts+300 <= now:
                o,h,l,c = [float(x[k]) for k in ("open","high","low","close")]
                rows.append({"timestamp":ts,"open":o,"high":h,"low":l,"close":c})
        except Exception:
            continue
    rows.sort(key=lambda x:x["timestamp"])
    if len(rows)<35:
        raise RuntimeError(f"شموع M5 غير كافية: {len(rows)}")
    return rows


def _store_and_alert(tf, sig):
    key = (tf, sig["ts"])
    if _LAST[tf] == sig["ts"]:
        return
    _LAST[tf] = sig["ts"]
    t = sig["targets"]
    tps = t + [None] * (3-len(t))
    with closing(core.db()) as c:
        cur = c.execute("""INSERT OR IGNORE INTO asia_trades
          (tf,signal_ts,side,entry,stop,tp1,tp2,tp3) VALUES(?,?,?,?,?,?,?,?)""",
          (tf,sig["ts"],sig["side"],sig["entry"],sig["stop"],tps[0],tps[1],tps[2]))
        c.commit()
        inserted = cur.rowcount == 1
    if inserted:
        lines = [f"🎯 {NAME}", f"الإطار: {tf} | XAU/USD",
          f"الاتجاه: {sig['side']}", f"الدخول المرجعي: {sig['entry']:.3f}",
          f"وقف ثابت: {sig['stop']:.3f} (10.00$)"]
        lines += [f"TP{i+1} دعم/مقاومة: {v:.3f}" for i,v in enumerate(t)]
        lines += ["نموذج تقريبي: sweep + MSS proxy + أقرب swing levels.",
                  "إشارة تحليلية فقط؛ التنفيذ يدوي ولا توجد أوامر للوسيط."]
        core.broadcast("\n".join(lines))


async def _live_loop():
    while True:
        try:
            if _ENABLED:
                from app import structural_live as st
                m30,_ = st._fetch_live_bars()
                s30 = _detect(m30)
                if s30: _store_and_alert("M30",s30)
                m5 = _m5_bars()
                s5 = _detect(m5)
                if s5: _store_and_alert("M5",s5)
        except Exception as e:
            print(f"ASIA SNIPER live check: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(60)


def status_text():
    _init_db()
    with closing(core.db()) as c:
        n = c.execute("SELECT COUNT(*) FROM asia_trades").fetchone()[0]
    return f"{NAME}\nالحالة: {'مفعّلة' if _ENABLED else 'متوقفة'}\nالإشارات المحفوظة: {n}\nSL ثابت 10$؛ الأهداف من مستويات الدعم/المقاومة السابقة."


def handle_command(command, chat_id, background_tasks):
    _init_db()
    if command == "/asia_on":
        _set_enabled(True)
        core.send(chat_id, "✅ تم تفعيل مراقبة ASIA SNIPER Experimental على M5 وM30.")
    elif command == "/asia_off":
        _set_enabled(False)
        core.send(chat_id, "⏸️ تم إيقاف إشارات ASIA SNIPER. الاستراتيجية الأصلية لم تتغير.")
    elif command == "/asia_status":
        core.send(chat_id, status_text())
    elif command == "/asia_backtest":
        background_tasks.add_task(run_backtest, chat_id)
        core.send(chat_id, "🧪 بدأ باك تست ASIA SNIPER التقريبي لـ M30 ثم M5.")
    elif command == "/asia_backtest_m5":
        background_tasks.add_task(run_backtest_m5, chat_id)
        core.send(chat_id, "🧪 بدأ اختبار ASIA SNIPER M5 فقط. لن يتم تشغيل اختبار M30.")
    else:
        return False
    return True


def _simulate(bars, tf):
    trades=[]
    next_i=0
    for i in range(34,len(bars)-1):
        if i<next_i: continue
        sig=_detect(bars[:i+1])
        if not sig: continue
        side=sig["side"]; entry=bars[i+1]["open"]
        stop=entry-SL if side=="BUY" else entry+SL
        targets=sig["targets"]
        hit=[False]*len(targets)
        pnl=0.0; end=min(i+1+(24 if tf=="M30" else 24),len(bars)-1)
        reason="TIME"
        for j in range(i+1,end+1):
            b=bars[j]
            sh=b["low"]<=stop if side=="BUY" else b["high"]>=stop
            th=[(b["high"]>=x if side=="BUY" else b["low"]<=x) for x in targets]
            if sh:
                pnl += sum((targets[k]-entry if side=="BUY" else entry-targets[k])/len(targets) for k in range(len(targets)) if hit[k])
                pnl -= sum(1 for x in hit if not x)*SL/len(targets)
                reason="SL"; end=j; break
            for k,v in enumerate(th):
                if v and not hit[k]:
                    hit[k]=True
                    pnl += (targets[k]-entry if side=="BUY" else entry-targets[k])/len(targets)
            if all(hit): reason="TP"; end=j; break
        if reason=="TIME":
            move=(bars[end]["close"]-entry)*(1 if side=="BUY" else -1)
            pnl += move*sum(1 for x in hit if not x)/len(targets)
            # Unhit portions are marked to market at time exit too.
            pnl += move*sum(1 for x in hit if not x)/len(targets) if False else move*(sum(not x for x in hit)/len(targets))
        trades.append({"side":side,"pnl":pnl,"hit":hit,"reason":reason})
        next_i=end+1
    return trades


def _report(trades,tf,n):
    if not trades: return f"ASIA SNIPER {tf}: لا توجد صفقات مؤهلة ضمن البيانات."
    net=sum(x["pnl"] for x in trades)
    gp=sum(x["pnl"] for x in trades if x["pnl"]>0)
    gl=-sum(x["pnl"] for x in trades if x["pnl"]<0)
    eq=peak=dd=0.0
    for x in trades:
        eq+=x["pnl"]; peak=max(peak,eq); dd=max(dd,peak-eq)
    return (f"🧪 ASIA SNIPER Experimental — {tf}\nالشموع: {n} | الصفقات: {len(trades)}\n"
      f"BUY: {sum(x['side']=='BUY' for x in trades)} | SELL: {sum(x['side']=='SELL' for x in trades)}\n"
      f"TP1: {sum(bool(x['hit'] and x['hit'][0]) for x in trades)} | SL: {sum(x['reason']=='SL' for x in trades)}\n"
      f"Net: {net:+.2f}$ | PF: {(gp/gl if gl else (99 if gp else 0)):.2f} | Max DD: {dd:.2f}$\n"
      "دخول افتتاح الشمعة التالية؛ SL ثابت 10$؛ الأهداف مستويات swing سابقة؛ حد أقصى 24 شمعة؛ "
      "أولوية SL إذا لمس الوقف والهدف في الشمعة نفسها. لا تشمل النتائج السبريد/العمولة/الانزلاق.")


def run_backtest_m5(chat_id):
    """Run only the ASIA SNIPER M5 historical backtest; never fetch or report M30."""
    try:
        from app import structural_live as st
        m5 = st._fetch_m5_backtest_bars(2026)
        core.send(chat_id, _report(_simulate(m5, "M5"), "M5", len(m5)))
    except Exception as e:
        core.send(chat_id, f"❌ ASIA M5 backtest failed: {str(e)[:180]}")


def run_backtest(chat_id):
    try:
        from app import structural_live as st
        m30=st._fetch_backtest_year_bars(2026)
        core.send(chat_id,_report(_simulate(m30,"M30"),"M30",len(m30)))
    except Exception as e:
        core.send(chat_id,f"❌ ASIA M30 backtest failed: {str(e)[:180]}")
    try:
        m5=st._fetch_m5_backtest_bars(2026)
        core.send(chat_id,_report(_simulate(m5,"M5"),"M5",len(m5)))
    except Exception as e:
        core.send(chat_id,f"❌ ASIA M5 backtest failed: {str(e)[:180]}")


@core.app.on_event("startup")
async def start_asia_sniper():
    _init_db()
    asyncio.create_task(_live_loop())
