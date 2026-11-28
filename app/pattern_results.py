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
          take_profit FROM signals WHERE updated>=? AND status!='UNTRACKED'""",(since,)).fetchall()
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
