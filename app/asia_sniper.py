"""ASIA SNIPER Experimental: approximate liquidity-sweep/MSS/retest model.
Runs independently inside the existing FastAPI/Telegram engine. No broker execution.
"""
import asyncio
from contextlib import closing
from datetime import datetime, timezone

from app import math_flow as core

NAME = "PHARAOH TRADE — الصفقة الفرعونية"
SL = 10.0
_ENABLED = False
_LAST = {"M5": None}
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
        _ENABLED = True
        c.execute("INSERT OR REPLACE INTO asia_settings(key,value) VALUES('enabled','1')")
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


def _tf_params(tf):
    return {"M5":{"sweep_lookback":18,"retest_expiry":8,"near_atr":0.35,"displacement":1.15,"wick_body":1.5},
            "M30":{"sweep_lookback":14,"retest_expiry":6,"near_atr":0.30,"displacement":1.10,"wick_body":1.4}}[tf]


def _atr(bars,end,period=14):
    vals=[]
    for k in range(max(1,end-period+1),end+1):
        b,pr=bars[k],bars[k-1]
        vals.append(max(b["high"]-b["low"],abs(b["high"]-pr["close"]),abs(b["low"]-pr["close"])))
    return sum(vals)/len(vals) if vals else 0.0


def _pivot_high(bars,i):
    return i>=2 and i+2<len(bars) and all(bars[i]["high"]>bars[j]["high"] for j in (i-2,i-1,i+1,i+2))


def _pivot_low(bars,i):
    return i>=2 and i+2<len(bars) and all(bars[i]["low"]<bars[j]["low"] for j in (i-2,i-1,i+1,i+2))


def _confirmed_pivots(bars,end):
    hs=[]; ls=[]
    for i in range(2,end-1):
        if i+2<=end:
            if _pivot_high(bars,i): hs.append((i,bars[i]["high"]))
            if _pivot_low(bars,i): ls.append((i,bars[i]["low"]))
    return hs,ls


def _detect(bars,tf="M30"):
    """ASIA FLOW: Accumulation -> MSS -> CISD -> FVG -> first-touch entry."""
    if len(bars) < 40:
        return None
    last = len(bars) - 1
    # Find the most recent compact sideways range before a directional break.
    # Accumulation is automatic: 8-20 completed candles with bounded total range.
    candidates = []
    for width in range(8, 21):
        a = last - width - 2
        z = last - 2
        if a < 20:
            continue
        sample = bars[a:z]
        atr = _atr(bars, z - 1)
        if atr <= 0:
            continue
        hi = max(x["high"] for x in sample)
        lo = min(x["low"] for x in sample)
        if hi - lo <= 3.0 * atr:
            candidates.append((width, a, z, hi, lo, atr))
    if not candidates:
        return None
    width, a, z, range_hi, range_lo, av = min(candidates, key=lambda x: x[0])
    # Market structure shift: a decisive close beyond the accumulation boundary.
    mss_i = z
    mss = bars[mss_i]
    if mss["close"] > range_hi and mss["close"] > mss["open"]:
        side = "BUY"
    elif mss["close"] < range_lo and mss["close"] < mss["open"]:
        side = "SELL"
    else:
        return None
    if mss["high"] - mss["low"] < 0.8 * av:
        return None
    # CISD: displacement closes through the open of the latest opposing candle
    # formed during accumulation.
    opposing = [bars[k] for k in range(a, z)
                if (bars[k]["close"] < bars[k]["open"] if side == "BUY"
                    else bars[k]["close"] > bars[k]["open"])]
    if not opposing:
        return None
    cisd_level = opposing[-1]["open"]
    if not (mss["close"] > cisd_level if side == "BUY" else mss["close"] < cisd_level):
        return None
    # Three-candle FVG created by the MSS/displacement leg.
    if mss_i < 2:
        return None
    left, right = bars[mss_i - 2], mss
    if side == "BUY":
        if left["high"] >= right["low"]:
            return None
        zone = (left["high"], right["low"])
    else:
        if left["low"] <= right["high"]:
            return None
        zone = (right["high"], left["low"])
    # Entry is triggered on the first subsequent touch of the FVG, not after
    # another confirmation candle. Use the first tradable price inside the gap.
    touch_i = None
    entry = None
    for k in range(mss_i + 1, last + 1):
        b = bars[k]
        if b["low"] <= zone[1] and b["high"] >= zone[0]:
            touch_i = k
            if side == "BUY":
                entry = min(max(b["open"], zone[0]), zone[1])
            else:
                entry = max(min(b["open"], zone[1]), zone[0])
            break
    if touch_i != last or entry is None:
        return None
    # Nearest confirmed opposing swing beyond entry: BUY -> resistance, SELL -> support.
    levels = _targets(bars[:touch_i], side, entry)
    if not levels:
        return None
    target = levels[0]
    if (side == "BUY" and target <= entry) or (side == "SELL" and target >= entry):
        return None
    return {"side": side, "entry": float(entry),
            "stop": float(entry - SL if side == "BUY" else entry + SL),
            "targets": [float(target)], "ts": bars[touch_i]["timestamp"],
            "confidence": 0, "conditions": ["Accumulation", "MSS", "CISD", "FVG", "First touch"],
            "zone": zone}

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
        side_ar = "شراء 🟢 BUY" if sig["side"] == "BUY" else "بيع 🔴 SELL"
        lines = [
          "👑 PHARAOH TRADE | الصفقة الفرعونية",
          "━━━━━━━━━━━━━━━━━━",
          "🥇 الأصل: XAU/USD | ⏱ الإطار: M5",
          f"📍 الاتجاه: {side_ar}",
          f"🎯 الدخول المرجعي: {sig['entry']:.3f}",
          f"🛡 وقف الخسارة الثابت: {sig['stop']:.3f} (10.00$)",
          *[f"🏆 الهدف الهيكلي الأقرب: {v:.3f}" for v in t],
          "━━━━━━━━━━━━━━━━━━",
          "🔎 سبب الدخول:",
          "✅ Accumulation — نطاق تجميع",
          "✅ MSS — كسر هيكل السوق بإغلاق اندفاعي",
          "✅ CISD — تأكيد اتجاه الإزاحة",
          "✅ FVG — فجوة قيمة عادلة",
          "✅ First Touch — أول إعادة لمس للفجوة",
          "━━━━━━━━━━━━━━━━━━",
          "تنبيه تحليلي فقط؛ التنفيذ يدوي ولا يرسل البوت أوامر للوسيط."
        ]
        core.broadcast("\n".join(lines))


def evaluate_once():
    """Primary Pharaoh Trade engine: evaluate completed M5 candles only."""
    _init_db()
    if not _ENABLED:
        return None
    bars = _m5_bars()
    sig = _detect(bars, "M5")
    last = bars[-1]
    core.STATE.update({
        "status": "running",
        "message": "PHARAOH TRADE يعمل باستمرار على XAU/USD M5",
        "last_check": core.now_iso(),
        "last_candle": datetime.fromtimestamp(last["timestamp"], timezone.utc).isoformat(),
        "price": last["close"], "score": None, "factors": {
            "strategy": NAME, "timeframe": "M5",
            "conditions": sig.get("conditions", []) if sig else []
        }
    })
    if sig:
        _store_and_alert("M5", sig)
        return sig
    return None


def status_text():
    _init_db()
    with closing(core.db()) as c:
        n = c.execute("SELECT COUNT(*) FROM asia_trades").fetchone()[0]
    return f"{NAME}\nالحالة: {'مفعّلة' if _ENABLED else 'متوقفة'}\nالإشارات المحفوظة: {n}\nSL ثابت 10$؛ الهدف أقرب مقاومة للشراء أو أقرب دعم للبيع؛ SL ثابت 10$."


def handle_command(command, chat_id, background_tasks):
    _init_db()
    if command in ("/flow_on", "/asia_on"):
        _set_enabled(True)
        core.send(chat_id, "✅ تم تفعيل الصفقة الفرعونية — التحليل المستمر على M5 فقط.")
    elif command in ("/flow_off", "/asia_off"):
        _set_enabled(False)
        core.send(chat_id, "⏸️ تم إيقاف إشارات الصفقة الفرعونية.")
    elif command in ("/flow_status", "/asia_status"):
        core.send(chat_id, status_text())
    elif command in ("/flow_backtest", "/asia_backtest"):
        background_tasks.add_task(run_backtest, chat_id)
        core.send(chat_id, "🧪 بدأ باك تست ASIA FLOW لـ M30 ثم M5.")
    elif command in ("/flow_backtest_m5", "/asia_backtest_m5"):
        background_tasks.add_task(run_backtest_m5, chat_id)
        core.send(chat_id, "🧪 بدأ اختبار ASIA FLOW M5 فقط. لن يتم تشغيل اختبار M30.")
    else:
        return False
    return True


def _simulate(bars, tf):
    trades=[]
    next_i=0
    for i in range(34,len(bars)-1):
        if i<next_i: continue
        sig=_detect(bars[:i+1], tf)
        if not sig: continue
        side=sig["side"]; entry=sig["entry"]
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
    return (f"🧪 ASIA FLOW — {tf}\nالشموع: {n} | الصفقات: {len(trades)}\n"
      f"BUY: {sum(x['side']=='BUY' for x in trades)} | SELL: {sum(x['side']=='SELL' for x in trades)}\n"
      f"TP1: {sum(bool(x['hit'] and x['hit'][0]) for x in trades)} | SL: {sum(x['reason']=='SL' for x in trades)}\n"
      f"Net: {net:+.2f}$ | PF: {(gp/gl if gl else (99 if gp else 0)):.2f} | Max DD: {dd:.2f}$\n"
      "دخول عند أول لمس FVG؛ SL ثابت 10$؛ الهدف أقرب مقاومة للشراء أو دعم للبيع؛ "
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
    # Shared core engine_loop calls evaluate_once every polling cycle.
