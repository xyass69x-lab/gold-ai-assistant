from contextlib import closing
from datetime import datetime, timezone, timedelta

def scan_patterns(bars):
    # Closed-candle annotations only; never a signal gate.
    if len(bars) < 5:
        return []
    b = bars[-2]
    p = bars[-3]
    o,c,h,l = (float(b[k]) for k in ("open","close","high","low"))
    po,pc = (float(p[k]) for k in ("open","close"))
    span = h-l
    if span <= 0:
        return []
    body = abs(c-o)
    upper = h-max(o,c)
    lower = min(o,c)-l
    out=[]
    if body <= span*.1: out.append("Doji")
    if body <= span*.3: out.append("Spinning Top")
    if body > 0 and lower >= 2*body and upper <= body: out.append("Hammer-like")
    if body > 0 and upper >= 2*body and lower <= body: out.append("Shooting-star-like")
    if c>o and pc<po and o<=pc and c>=po: out.append("Bullish Engulfing")
    if c<o and pc>po and o>=pc and c<=po: out.append("Bearish Engulfing")
    if body >= span*.9: out.append("Marubozu-like")
    recent=bars[-22:-2]
    if recent:
        hi=max(float(x["high"]) for x in recent)
        lo=min(float(x["low"]) for x in recent)
        if c>hi: out.append("20-bar resistance breakout")
        if c<lo: out.append("20-bar support breakdown")
        if h>hi and c<hi: out.append("Upper liquidity sweep")
        if l<lo and c>lo: out.append("Lower liquidity sweep")
    return out

def weekly_results(db):
    since=(datetime.now(timezone.utc)-timedelta(days=7)).isoformat()
    with closing(db()) as conn:
        rows=conn.execute("""SELECT status,tp1_hit,entry,stop_loss,take_profit_1,
          take_profit FROM signals WHERE COALESCE(closed_at, updated)>=? AND status!='UNTRACKED'""",(since,)).fetchall()
    wins=losses=active=expired=0
    total=0.0
    for status,tp1,entry,stop,t1,t2 in rows:
        risk=abs(entry-stop)
        if risk<=0: continue
        if status=="TP2_HIT":
            wins+=1
            total+=(abs(t1-entry)+abs(t2-entry))/(2*risk) if t1 else abs(t2-entry)/risk
        elif status=="BREAKEVEN":
            wins+=1
            total+=abs(t1-entry)/(2*risk) if t1 else 0
        elif status=="STOP_LOSS":
            losses+=1
            total-=1
        elif status in ("OPEN","TP1_HIT"): active+=1
        else: expired+=1
    return (f"📊 نتائج آخر 7 أيام — XAU/USD\nرابحة: {wins} | خاسرة: {losses}\n"
            f"مفتوحة: {active} | منتهية/غير محسومة: {expired}\n"
            f"الصافي النظري: {total:+.2f}R\n"
            "حسب إدارة 50% عند TP1 والباقي عند TP2، دون السبريد والانزلاق. "
            "الصفقات المفتوحة لا تدخل في الصافي.")

_base_scan = scan_patterns
def scan_patterns(bars):
    out = _base_scan(bars)
    if len(bars) < 8:
        return out
    try:
        b = bars[-4:-1]  # three closed candles
        v = [{k: float(x[k]) for k in ("open","close","high","low")} for x in b]
        a,m,c = v
        def body(x): return abs(x["close"]-x["open"])
        def bull(x): return x["close"]>x["open"]
        def inside(x,y):
            return min(x["open"],x["close"])>=min(y["open"],y["close"]) and max(x["open"],x["close"])<=max(y["open"],y["close"])
        if body(m)<=body(a)*0.5 and inside(m,a):
            if not bull(a) and bull(m): out.append("Bullish Harami")
            if bull(a) and not bull(m): out.append("Bearish Harami")
        if abs(a["high"]-m["high"])<=max(a["high"]-a["low"],m["high"]-m["low"])*0.05 and bull(a) and not bull(m): out.append("Bearish Tweezer Top")
        if abs(a["low"]-m["low"])<=max(a["high"]-a["low"],m["high"]-m["low"])*0.05 and not bull(a) and bull(m): out.append("Bullish Tweezer Bottom")
        mid=(a["open"]+a["close"])/2
        if not bull(a) and bull(m) and m["close"]>mid and m["close"]<a["open"]: out.append("Bullish Piercing Line")
        if bull(a) and not bull(m) and m["close"]<mid and m["close"]>a["open"]: out.append("Bearish Dark Cloud")
        if body(m)<=body(a)*0.4 and body(c)>=body(a)*0.6:
            if not bull(a) and bull(c) and c["close"]>mid: out.append("Bullish Morning Star")
            if bull(a) and not bull(c) and c["close"]<mid: out.append("Bearish Evening Star")
        if all(bull(x) for x in v) and a["close"]<m["close"]<c["close"]: out.append("Bullish Three Soldiers")
        if all(not bull(x) for x in v) and a["close"]>m["close"]>c["close"]: out.append("Bearish Three Crows")
        if m["high"]<=a["high"] and m["low"]>=a["low"]: out.append("Inside Bar")
    except (KeyError,ValueError,TypeError,IndexError):
        pass
    return list(dict.fromkeys(out))

_candle_scan = scan_patterns
def scan_patterns(bars):
    out = _candle_scan(bars)
    try:
        b = bars[-81:-1]
        if len(b) < 40:
            return out
        h = [float(x["high"]) for x in b]
        l = [float(x["low"]) for x in b]
        scale = sum(h[i]-l[i] for i in range(len(b))) / len(b)
        if scale <= 0:
            return out
        tol = scale * 1.5
        peaks = [i for i in range(2,len(b)-2) if h[i] == max(h[i-2:i+3])]
        lows = [i for i in range(2,len(b)-2) if l[i] == min(l[i-2:i+3])]
        def near(a,c): return abs(a-c) <= tol
        if len(peaks)>=3:
            a,m,c=peaks[-3:]
            if h[m]>max(h[a],h[c])+tol and near(h[a],h[c]):
                out.append("Bearish Head and Shoulders")
        if len(lows)>=3:
            a,m,c=lows[-3:]
            if l[m]<min(l[a],l[c])-tol and near(l[a],l[c]):
                out.append("Bullish Inverse Head and Shoulders")
        if len(peaks)>=2 and near(h[peaks[-1]],h[peaks[-2]]):
            out.append("Bearish Double Top")
        if len(lows)>=2 and near(l[lows[-1]],l[lows[-2]]):
            out.append("Bullish Double Bottom")
        if len(peaks)>=2 and len(lows)>=2:
            p,q=h[peaks[-2]],h[peaks[-1]]
            u,v=l[lows[-2]],l[lows[-1]]
            if near(p,q) and v>u+tol:
                out.append("Bullish Ascending Triangle")
            if near(u,v) and q<p-tol:
                out.append("Bearish Descending Triangle")
            if q<p-tol and v>u+tol:
                out.append("Symmetrical Triangle")
            if q>p+tol and v>u+tol:
                out.append("Rising Channel")
            if q<p-tol and v<u-tol:
                out.append("Falling Channel")
        # Geometric candidates only; confirmation requires subsequent breakout.
    except (ValueError,TypeError,KeyError,IndexError):
        pass
    return list(dict.fromkeys(out))

_classic_scan = scan_patterns
def scan_patterns(bars):
    out = _classic_scan(bars)
    try:
        b = bars[-81:-1]
        if len(b) < 30:
            return out
        h = [float(x["high"]) for x in b]
        l = [float(x["low"]) for x in b]
        c = float(b[-1]["close"])
        n = len(b)
        def slope(v):
            return (v[-1]-v[0]) / max(1,len(v)-1)
        hi,lo = h[-20:],l[-20:]
        hs,ls = slope(hi),slope(lo)
        width = max(hi)-min(lo)
        if width <= 0:
            return out
        tol = width * 0.08
        if max(hi)-min(hi)<tol and max(lo)-min(lo)<tol:
            out.append("Rectangle Range")
        if hs>0 and ls>0 and abs(hs-ls)*20<tol:
            out.append("Rising Channel")
        if hs<0 and ls<0 and abs(hs-ls)*20<tol:
            out.append("Falling Channel")
        # Flag and pennant candidates require a preceding impulse.
        impulse = float(b[-21]["close"])-float(b[-30]["close"])
        if abs(impulse)>width:
            if impulse>0 and hs<0 and ls<0:
                out.append("Bullish Flag")
            if impulse<0 and hs>0 and ls>0:
                out.append("Bearish Flag")
            if hs<0 and ls>0:
                out.append("Bullish Pennant" if impulse>0 else "Bearish Pennant")
        # Rounded formations: approximate three-point geometry.
        mid = n//2
        if h[mid]>h[0] and h[mid]>h[-1] and abs(h[0]-h[-1])<width*.15:
            out.append("Bearish Rounded Top")
        if l[mid]<l[0] and l[mid]<l[-1] and abs(l[0]-l[-1])<width*.15:
            out.append("Bullish Rounded Bottom")
        if c>max(hi[:-1]): out.append("Bullish Range Breakout")
        if c<min(lo[:-1]): out.append("Bearish Range Breakdown")
    except (KeyError,ValueError,TypeError,IndexError):
        pass
    return list(dict.fromkeys(out))
