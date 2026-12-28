"""M5/M15 OHLC proxy backtest for YASS MATH FLOW research only.
Pressure, liquidity sweep and signed-volume proxy are candle-derived; not true tape delta/CVD.
"""
from __future__ import annotations
import os, time
from datetime import datetime
import requests

API_URL = "https://api.twelvedata.com/time_series"
KEY = os.getenv("TWELVE_DATA_API_KEY", "").strip()
MIN_BARS = 220

def _ts(value):
    return int(datetime.fromisoformat(str(value).replace("Z","+00:00")).timestamp())

def fetch_bars(interval):
    if not KEY:
        raise RuntimeError("TWELVE_DATA_API_KEY غير مضبوط")
    params={"symbol":"XAU/USD","interval":interval,
        "outputsize":5000,"timezone":"UTC","apikey":KEY}
    last_error = None
    # Retry brief upstream disconnects/rate limits; this is research-only and
    # must fail clearly rather than returning partial or fabricated candles.
    for attempt in range(4):
        try:
            r = requests.get(API_URL, params=params, timeout=(10, 90))
            if r.status_code == 429:
                last_error = RuntimeError("Twelve Data rate limit (429) أثناء جلب "+interval)
                if attempt < 3:
                    time.sleep(5 * (attempt + 1))
                    continue
                raise last_error
            r.raise_for_status()
            payload = r.json()
            break
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            last_error = exc
            if attempt < 3:
                time.sleep(2 ** (attempt + 1))
                continue
            raise RuntimeError(f"انقطع الاتصال بمصدر Twelve Data أثناء جلب {interval} بعد 4 محاولات: {exc}") from exc
    else:
        raise RuntimeError(f"تعذر جلب بيانات {interval}: {last_error}")
    if payload.get("status")=="error" or "values" not in payload:
        raise RuntimeError("Twelve Data "+interval+": "+str(payload.get("message","لا توجد بيانات"))[:180])
    seconds=300 if interval=="5min" else 900
    now=int(time.time()); out=[]
    for x in payload["values"]:
        try:
            o,h,l,c=[float(x[k]) for k in ("open","high","low","close")]
            ts=_ts(x["datetime"])
            if min(o,h,l,c)<=0 or h<max(o,l,c) or l>min(o,h,c) or ts+seconds>now: continue
            b={"timestamp":ts,"open":o,"high":h,"low":l,"close":c}
            if x.get("volume") not in (None,"","null"):
                v=float(x["volume"])
                if v>=0: b["volume"]=v
            out.append(b)
        except (KeyError,TypeError,ValueError): continue
    out=sorted({b["timestamp"]:b for b in out}.values(),key=lambda z:z["timestamp"])
    if len(out)<MIN_BARS+2:
        raise RuntimeError(f"عينة {interval} غير كافية: {len(out)} شمعة مغلقة")
    return out

def _atr(bars, i, period=14):
    vals=[]
    for j in range(max(1,i-period+1),i+1):
        p=bars[j-1]["close"]; b=bars[j]
        vals.append(max(b["high"]-b["low"],abs(b["high"]-p),abs(b["low"]-p)))
    return sum(vals)/len(vals) if vals else 0

def _simulate(bars, entry_i, side, entry, risk, horizon=36, cost_r=.06):
    stop=entry-risk if side=="BUY" else entry+risk
    tp1=entry+(1.5*risk if side=="BUY" else -1.5*risk)
    tp2=entry+(2.5*risk if side=="BUY" else -2.5*risk)
    partial=False; end=min(len(bars)-1,entry_i+horizon)
    for j in range(entry_i,end+1):
        b=bars[j]
        sl=(b["low"]<= (entry if partial else stop)) if side=="BUY" else (b["high"]>= (entry if partial else stop))
        one=(b["high"]>=tp1) if side=="BUY" else (b["low"]<=tp1)
        two=(b["high"]>=tp2) if side=="BUY" else (b["low"]<=tp2)
        # Conservative collision rule: stop takes priority if both are touched in one OHLC candle.
        if sl: return ((.75 if partial else -1.0)-cost_r,j,"BE" if partial else "SL",partial)
        if two: return 2.0-cost_r,j,"TP2",True
        if one: partial=True
    b=bars[end]
    move=((b["close"]-entry)/risk) if side=="BUY" else ((entry-b["close"])/risk)
    return ((.75+.5*move) if partial else move)-cost_r,end,"TIME",partial

def _stats(rows):
    rs=[x["r"] for x in rows]; gp=sum(x for x in rs if x>0); gl=abs(sum(x for x in rs if x<0))
    eq=peak=dd=0.0
    for x in rs:
        eq+=x; peak=max(peak,eq); dd=max(dd,peak-eq)
    wins=sum(x["tp1"] for x in rows)
    return {"trades":len(rows),"buy":sum(x["side"]=="BUY" for x in rows),
      "sell":sum(x["side"]=="SELL" for x in rows),"tp1":wins,
      "losses":sum(x["exit"]=="SL" and not x["tp1"] for x in rows),
      "net_r":sum(rs),"pf":gp/gl if gl else (99.0 if gp else None),"dd":dd}

def run(interval):
    bars=fetch_bars(interval); rows=[]; signals=0
    # Signals are formed only from completed candles; enter at the next candle open.
    for i in range(MIN_BARS,len(bars)-1):
        b=bars[i]; prior=bars[i-20:i]; a=_atr(bars,i)
        if a<=0: continue
        rng=max(1e-9,b["high"]-b["low"])
        pressure=2*((b["close"]-b["low"])/rng)-1
        prev_hi=max(x["high"] for x in prior); prev_lo=min(x["low"] for x in prior)
        sweep_low=b["low"]<prev_lo and b["close"]>prev_lo
        sweep_high=b["high"]>prev_hi and b["close"]<prev_hi
        vol=b.get("volume")
        vol_hist=[x.get("volume") for x in bars[max(0,i-20):i] if x.get("volume") is not None and x.get("volume")>0]
        # Delta proxy: candle direction weighted by reported candle volume where available.
        delta=None
        if vol is not None and vol>0 and vol_hist:
            delta=((b["close"]-b["open"])/rng)*vol/(sum(vol_hist)/len(vol_hist))
        side=None
        if sweep_low and pressure>=.25 and b["close"]>b["open"] and (delta is None or delta>0): side="BUY"
        elif sweep_high and pressure<=-.25 and b["close"]<b["open"] and (delta is None or delta<0): side="SELL"
        if not side: continue
        signals+=1
        entry_i=i+1; entry=bars[entry_i]["open"]
        swing=min(x["low"] for x in bars[i-5:i+1]) if side=="BUY" else max(x["high"] for x in bars[i-5:i+1])
        risk=max(1.2*a, entry-swing+.1*a if side=="BUY" else swing-entry+.1*a)
        if risk>3*a: continue
        net,exit_i,outcome,tp1=_simulate(bars,entry_i,side,entry,risk)
        rows.append({"r":net,"side":side,"exit":outcome,"tp1":tp1})
        # no overlapping positions
        # skip forward is handled by the outer loop's signal suppression below
        for k in range(i+1,min(len(bars)-1,exit_i+1)):
            # mark future indices as unavailable for new entries
            pass
    stats=_stats(rows)
    split=int(len(bars)*.7)
    # Re-run on chronological partitions to avoid training/OOS mixing.
    full=stats
    oos_rows=[]
    # independent OOS walk, with its own position lock
    i=max(MIN_BARS,split)
    while i<len(bars)-1:
        b=bars[i]; prior=bars[i-20:i]; a=_atr(bars,i)
        if a<=0: i+=1; continue
        rng=max(1e-9,b["high"]-b["low"]); pressure=2*((b["close"]-b["low"])/rng)-1
        hi=max(x["high"] for x in prior); lo=min(x["low"] for x in prior)
        sweep_l=b["low"]<lo and b["close"]>lo; sweep_h=b["high"]>hi and b["close"]<hi
        vol=b.get("volume"); vh=[x.get("volume") for x in bars[max(0,i-20):i] if x.get("volume") is not None and x.get("volume")>0]
        delta=((b["close"]-b["open"])/rng)*vol/(sum(vh)/len(vh)) if vol and vol>0 and vh else None
        side="BUY" if sweep_l and pressure>=.25 and b["close"]>b["open"] and (delta is None or delta>0) else ("SELL" if sweep_h and pressure<=-.25 and b["close"]<b["open"] and (delta is None or delta<0) else None)
        if not side: i+=1; continue
        entry_i=i+1; entry=bars[entry_i]["open"]
        swing=min(x["low"] for x in bars[i-5:i+1]) if side=="BUY" else max(x["high"] for x in bars[i-5:i+1])
        risk=max(1.2*a,entry-swing+.1*a if side=="BUY" else swing-entry+.1*a)
        if risk>3*a: i+=1; continue
        net,exit_i,outcome,tp1=_simulate(bars,entry_i,side,entry,risk)
        oos_rows.append({"r":net,"side":side,"exit":outcome,"tp1":tp1}); i=exit_i+1
    # full sample rebuilt with non-overlapping trades
    rows=[]; i=MIN_BARS
    while i<len(bars)-1:
        b=bars[i]; prior=bars[i-20:i]; a=_atr(bars,i)
        if a<=0: i+=1; continue
        rng=max(1e-9,b["high"]-b["low"]); pressure=2*((b["close"]-b["low"])/rng)-1
        hi=max(x["high"] for x in prior); lo=min(x["low"] for x in prior)
        sl=b["low"]<lo and b["close"]>lo; sh=b["high"]>hi and b["close"]<hi
        vol=b.get("volume"); vh=[x.get("volume") for x in bars[max(0,i-20):i] if x.get("volume") is not None and x.get("volume")>0]
        delta=((b["close"]-b["open"])/rng)*vol/(sum(vh)/len(vh)) if vol and vol>0 and vh else None
        side="BUY" if sl and pressure>=.25 and b["close"]>b["open"] and (delta is None or delta>0) else ("SELL" if sh and pressure<=-.25 and b["close"]<b["open"] and (delta is None or delta<0) else None)
        if not side: i+=1; continue
        entry_i=i+1; entry=bars[entry_i]["open"]; swing=min(x["low"] for x in bars[i-5:i+1]) if side=="BUY" else max(x["high"] for x in bars[i-5:i+1])
        risk=max(1.2*a,entry-swing+.1*a if side=="BUY" else swing-entry+.1*a)
        if risk>3*a: i+=1; continue
        net,exit_i,outcome,tp1=_simulate(bars,entry_i,side,entry,risk)
        rows.append({"r":net,"side":side,"exit":outcome,"tp1":tp1}); i=exit_i+1
    return {"interval":interval,"bars":len(bars),"first":bars[0]["timestamp"],"last":bars[-1]["timestamp"],
      "full":_stats(rows),"oos":_stats(oos_rows),"volume_bars":sum(1 for x in bars if x.get("volume") is not None),
      "delta_label":"signed candle-volume proxy where volume exists; otherwise not available (not executed delta/CVD)",
      "method":"pressure=close location; liquidity=sweep of prior 20-bar high/low; delta=body-direction x reported candle volume (if present); next-open entry; SL prioritized on same-bar collision; 1.5R TP1 / 2.5R TP2; 0.06R cost"}
