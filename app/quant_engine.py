"""Integrated, causal quantitative decision engine for XAU/USD M30.

OHLC-derived liquidity/structure are proxies, not exchange order-book data.
All decisions use closed candles only. Research parameters are hypotheses.
"""
from __future__ import annotations
import math

MIN_BARS = 240
ATR_PERIOD = 14
HORIZON = 24
MIN_SCORE = 78
MIN_RR_TP1 = 1.25
MIN_RR_TP2 = 2.0
MAX_STOP_ATR = 2.8
PARTIAL_FRACTION = 0.5
COST_R = 0.05


def ema(values, period):
    out=[None]*len(values)
    if len(values)<period: return out
    a=2.0/(period+1); v=sum(values[:period])/period; out[period-1]=v
    for i in range(period,len(values)):
        v=a*values[i]+(1-a)*v; out[i]=v
    return out


def atr(bars, period=ATR_PERIOD):
    tr=[]
    for i,b in enumerate(bars):
        pc=bars[i-1]["close"] if i else b["close"]
        tr.append(max(b["high"]-b["low"],abs(b["high"]-pc),abs(b["low"]-pc)))
    out=[None]*len(bars)
    if len(tr)>=period:
        v=sum(tr[:period])/period; out[period-1]=v
        for i in range(period,len(tr)):
            v=(v*(period-1)+tr[i])/period; out[i]=v
    return out


def rsi(values, period=14):
    out=[None]*len(values)
    if len(values)<=period: return out
    changes=[values[i]-values[i-1] for i in range(1,len(values))]
    g=sum(max(x,0) for x in changes[:period])/period
    l=sum(max(-x,0) for x in changes[:period])/period
    def calc(g,l): return 100.0 if l==0 and g else (50.0 if l==0 else 100-100/(1+g/l))
    out[period]=calc(g,l)
    for i in range(period+1,len(values)):
        x=changes[i-1]; g=(g*(period-1)+max(x,0))/period
        l=(l*(period-1)+max(-x,0))/period; out[i]=calc(g,l)
    return out


def _clamp(x,lo=0.0,hi=1.0): return max(lo,min(hi,x))


def _features(bars, i, e20, e50, e200, av, rs):
    b=bars[i]; c=b["close"]; o=b["open"]; h=b["high"]; l=b["low"]
    rng=max(h-l,1e-12); body=abs(c-o)/rng
    loc=(c-l)/rng; up=(h-max(o,c))/rng; dn=(min(o,c)-l)/rng
    prior=bars[max(0,i-20):i]
    ph=max(x["high"] for x in prior); pl=min(x["low"] for x in prior)
    sweep_hi=h>ph and c<ph; sweep_lo=l<pl and c>pl
    bos_up=c>ph; bos_dn=c<pl
    disp=rng>=0.75*av[i] and body>=0.40
    bull=c>o and loc>=0.62
    bear=c<o and loc<=0.38
    # EMA retest requires touch/reclaim, not merely proximity.
    pb=(l<=e20[i]+0.12*av[i] and c>e20[i] and c>o)
    ps=(h>=e20[i]-0.12*av[i] and c<e20[i] and c<o)
    # FVG proxy: three-candle imbalance, confirmed only on current closed candle.
    fvg_bull=i>=2 and bars[i]["low"]>bars[i-2]["high"]
    fvg_bear=i>=2 and bars[i]["high"]<bars[i-2]["low"]
    # Trend regime and directional strength.
    bull_trend=(c>e200[i] and e20[i]>e50[i] and e50[i]>e200[i] and e200[i]>e200[i-8])
    bear_trend=(c<e200[i] and e20[i]<e50[i] and e50[i]<e200[i] and e200[i]<e200[i-8])
    # Volatility regime: compare current ATR with trailing ATR median.
    hist=[x for x in av[max(0,i-40):i] if x is not None]
    med=sorted(hist)[len(hist)//2] if hist else av[i]
    vol_ratio=av[i]/max(med,1e-12)
    # Efficiency ratio: directional displacement divided by travelled path.
    start=max(0,i-20); path=sum(abs(bars[k]["close"]-bars[k-1]["close"]) for k in range(start+1,i+1))
    er=abs(c-bars[start]["close"])/max(path,1e-12)
    # Volume is explicitly optional; spot OHLCV volume is not centralized traded volume.
    vols=[x.get("volume") for x in bars[max(0,i-20):i+1]]
    valid=[v for v in vols if isinstance(v,(int,float)) and v>0]
    vr=None
    if len(valid)>=10 and isinstance(vols[-1],(int,float)) and vols[-1]>0:
        baseline=sum(valid[:-1])/max(1,len(valid)-1); vr=vols[-1]/max(baseline,1e-12)
    return locals()


def analyze(bars, min_score=MIN_SCORE):
    if len(bars)<MIN_BARS: return None
    closes=[b["close"] for b in bars]
    e20,e50,e200=ema(closes,20),ema(closes,50),ema(closes,200)
    av,rs=atr(bars),rsi(closes); i=len(bars)-1
    if any(x[i] is None for x in (e20,e50,e200,av,rs)) or av[i]<=0: return None
    f=_features(bars,i,e20,e50,e200,av,rs)
    # Directional evidence; score is a quality index, never a win probability.
    common=8*(f["er"]>=0.35)+5*(0.65<=f["vol_ratio"]<=2.2)
    buy=22*f["bull_trend"]+14*(f["bos_up"] or f["sweep_lo"])+12*(f["bull"] and f["disp"])+10*f["pb"]+8*f["fvg_bull"]+8*(f["loc"]>=0.68)+7*(45<=rs[i]<=68)+common
    sell=22*f["bear_trend"]+14*(f["bos_dn"] or f["sweep_hi"])+12*(f["bear"] and f["disp"])+10*f["ps"]+8*f["fvg_bear"]+8*(f["loc"]<=0.32)+7*(32<=rs[i]<=55)+common
    # Extreme RSI is a late-entry penalty unless a genuine reversal confirmation exists.
    if rs[i]<20 and not (f["sweep_lo"] and f["bull"] and f["disp"]): sell-=18
    if rs[i]>80 and not (f["sweep_hi"] and f["bear"] and f["disp"]): buy-=18
    side="BUY" if buy>sell else ("SELL" if sell>buy else None)
    score=int(round(max(buy,sell)))
    trend_ok=f["bull_trend"] if side=="BUY" else f["bear_trend"]
    trigger=(f["bos_up"] or f["pb"] or (f["sweep_lo"] and f["bull"] and f["disp"])) if side=="BUY" else (f["bos_dn"] or f["ps"] or (f["sweep_hi"] and f["bear"] and f["disp"])) if side else False
    candle_ok=f["bull"] and f["disp"] if side=="BUY" else f["bear"] and f["disp"] if side=="SELL" else False
    # A confirmed liquidity sweep can reverse trend, but only with a strong reclaim.
    reversal_ok=(f["sweep_lo"] and f["bull"] and f["disp"]) if side=="BUY" else (f["sweep_hi"] and f["bear"] and f["disp"]) if side=="SELL" else False
    if not ((trend_ok and trigger and candle_ok) or reversal_ok) or score<min_score: side=None
    # Stop beyond structural invalidation, with volatility floor and ceiling.
    if side=="BUY":
        swing=min(x["low"] for x in bars[max(0,i-8):i+1])
        risk=max(1.15*av[i], closes[i]-swing+0.12*av[i])
    elif side=="SELL":
        swing=max(x["high"] for x in bars[max(0,i-8):i+1])
        risk=max(1.15*av[i], swing-closes[i]+0.12*av[i])
    else: risk=1.15*av[i]
    if risk>MAX_STOP_ATR*av[i]: side=None
    # Target levels are the next opposing liquidity pools; ATR fallback only if structurally clear.
    highs=[x["high"] for x in bars[max(0,i-60):i-2]]
    lows=[x["low"] for x in bars[max(0,i-60):i-2]]
    if side=="BUY":
        pools=sorted(x for x in highs if x>=closes[i]+MIN_RR_TP1*risk)
        t1=pools[0] if pools else closes[i]+max(1.5*av[i],MIN_RR_TP1*risk)
        farther=[x for x in highs if x>=closes[i]+MIN_RR_TP2*risk and x>t1+0.15*av[i]]
        t2=min(farther) if farther else closes[i]+max(3.0*av[i],MIN_RR_TP2*risk)
        rr1=(t1-closes[i])/risk; rr2=(t2-closes[i])/risk
    elif side=="SELL":
        pools=sorted((x for x in lows if x<=closes[i]-MIN_RR_TP1*risk),reverse=True)
        t1=pools[0] if pools else closes[i]-max(1.5*av[i],MIN_RR_TP1*risk)
        farther=[x for x in lows if x<=closes[i]-MIN_RR_TP2*risk and x<t1-0.15*av[i]]
        t2=max(farther) if farther else closes[i]-max(3.0*av[i],MIN_RR_TP2*risk)
        rr1=(closes[i]-t1)/risk; rr2=(closes[i]-t2)/risk
    else:
        t1=t2=closes[i]; rr1=rr2=0
    if side and (rr1<MIN_RR_TP1 or rr2<MIN_RR_TP2): side=None
    factors={
        "model":"Integrated Quant Engine v1",
        "regime":"BULL" if f["bull_trend"] else ("BEAR" if f["bear_trend"] else "RANGE/MIXED"),
        "trend":"صاعد" if f["bull_trend"] else ("هابط" if f["bear_trend"] else "مختلط/عرضي"),
        "rsi":round(rs[i],1),"atr":round(av[i],3),"volatility_ratio":round(f["vol_ratio"],2),
        "efficiency":round(f["er"],2),"body_ratio":round(f["body"],2),
        "candle_pressure_proxy":round(100*(2*f["loc"]-1),1),
        "upper_wick_pct":round(f["up"]*100,1),"lower_wick_pct":round(f["dn"]*100,1),
        "liquidity_sweep":"أعلى القمم" if f["sweep_hi"] else ("أسفل القيعان" if f["sweep_lo"] else "لا يوجد سحب مؤكد"),
        "structure":"BOS صاعد" if f["bos_up"] else ("BOS هابط" if f["bos_dn"] else ("استرداد سيولة" if f["sweep_hi"] or f["sweep_lo"] else "انتظار")),
        "fvg":"صاعد" if f["fvg_bull"] else ("هابط" if f["fvg_bear"] else "لا يوجد"),
        "displacement":"متحقق" if f["disp"] else "غير متحقق",
        "relative_volume":round(f["vr"],2) if f["vr"] is not None else None,
        "volume_note":"حجم المصدر اختياري وغير مركزي؛ لا يمثل تدفق أوامر البورصة" if f["vr"] is not None else "حجم غير متاح؛ لم نخترع بيانات سيولة",
        "buy_score":int(round(buy)),"sell_score":int(round(sell)),
        "risk_distance":round(risk,3),"rr_tp1":round(rr1,2),"rr_tp2":round(rr2,2),
        "trend_gate":bool(trend_ok),"trigger_gate":bool(trigger),"candle_gate":bool(candle_ok),
        "reversal_gate":bool(reversal_ok),"score_gate":bool(score>=min_score),
        "stop_gate":bool(risk<=MAX_STOP_ATR*av[i]),
        "rr_gate":bool(rr1>=MIN_RR_TP1 and rr2>=MIN_RR_TP2),
        "signal_filter":"مستوفٍ للشروط" if side else "مرفوض: التأكيد/المخاطرة/العائد غير كافٍ",
    }
    return {"side":side,"candidate_side":"BUY" if buy>sell else "SELL","score":score,
            "buy_score":int(round(buy)),"sell_score":int(round(sell)),
            "price":closes[i],"atr":av[i],"risk":risk,
            "stop":closes[i]-risk if side=="BUY" else closes[i]+risk if side=="SELL" else None,
            "tp1":t1 if side else None,"tp2":t2 if side else None,
            "factors":factors,"candle_at":bars[i].get("timestamp")}


def _simulate(bars, entry_i, side, entry, stop, tp1, tp2, cost_r=COST_R):
    risk=abs(entry-stop); hit1=False; last=min(len(bars)-1,entry_i+HORIZON)
    tp1_r=((tp1-entry)/risk) if side=="BUY" else ((entry-tp1)/risk)
    for j in range(entry_i,last+1):
        b=bars[j]
        sl=(b["low"]<= (entry if hit1 else stop)) if side=="BUY" else (b["high"]>= (entry if hit1 else stop))
        one=(b["high"]>=tp1) if side=="BUY" else (b["low"]<=tp1)
        two=(b["high"]>=tp2) if side=="BUY" else (b["low"]<=tp2)
        if sl: return (0.5*tp1_r if hit1 else -1.0)-cost_r,j,"BE" if hit1 else "SL"
        if two: return ((tp1-entry)/risk*0.5+(tp2-entry)/risk*0.5 if side=="BUY" else (entry-tp1)/risk*0.5+(entry-tp2)/risk*0.5)-cost_r,j,"TP2"
        if one: hit1=True
    move=(bars[last]["close"]-entry)/risk if side=="BUY" else (entry-bars[last]["close"])/risk
    return ((0.5*((tp1-entry)/risk if side=="BUY" else (entry-tp1)/risk)+0.5*move) if hit1 else move)-cost_r,last,"TIME"


def _stats(trades):
    rs=[t[0] for t in trades]; gp=sum(x for x in rs if x>0); gl=abs(sum(x for x in rs if x<0))
    eq=peak=dd=0.0
    for x in rs: eq+=x; peak=max(peak,eq); dd=max(dd,peak-eq)
    wins=sum(1 for x in rs if x>0); losses=sum(1 for x in rs if x<0)
    return {"trades":len(rs),"wins":wins,"losses":losses,"time_exits":sum(t[2]=="TIME" for t in trades),
            "win_rate":100*wins/(wins+losses) if wins+losses else None,
            "net_r":sum(rs),"profit_factor":gp/gl if gl else (99.0 if gp else None),"max_drawdown_r":dd}


def run_quant_backtest(bars, cost_r=COST_R, min_score=MIN_SCORE):
    if len(bars)<MIN_BARS+2: raise ValueError(f"Need at least {MIN_BARS+2} closed bars")
    trades=[]; i=MIN_BARS
    while i<len(bars)-1:
        r=analyze(bars[:i+1], min_score=min_score)
        if not r or not r["side"]: i+=1; continue
        side=r["side"]; entry_i=i+1; entry=bars[entry_i]["open"]
        # Rebase signal distances from signal close to next-bar executable open.
        risk=r["risk"]; stop=entry-risk if side=="BUY" else entry+risk
        tp1=entry+(r["tp1"]-r["price"]) if side=="BUY" else entry-(r["price"]-r["tp1"])
        tp2=entry+(r["tp2"]-r["price"]) if side=="BUY" else entry-(r["price"]-r["tp2"])
        net,exit_i,outcome=_simulate(bars,entry_i,side,entry,stop,tp1,tp2,cost_r)
        trades.append((net,side,outcome))
        i=exit_i+1
    overall=_stats(trades)
    overall.update({"model":"Integrated Quant Engine v1","bars":len(bars),"cost_r_per_trade":cost_r,"min_score":min_score,
        "by_side":{s:_stats([t for t in trades if t[1]==s]) for s in ("BUY","SELL")},
        "warning":"OHLC proxy only: no order book, centralized volume, news, real spread or slippage history."})
    return overall



def run_quant_diagnostics(bars, cost_r=COST_R):
    """Explain signal scarcity and compare score thresholds without changing live settings."""
    if len(bars) < MIN_BARS + 2:
        raise ValueError(f"Need at least {MIN_BARS+2} closed bars")
    counts = {
        "evaluated": 0, "bull_trend": 0, "bear_trend": 0,
        "bos_or_sweep": 0, "displacement_candle": 0,
        "trend_trigger_candle": 0, "reversal_confirmation": 0,
        "score_ge_65": 0, "score_ge_70": 0, "score_ge_75": 0,
        "score_ge_78": 0, "risk_within_limit": 0, "rr_pass": 0, "accepted_at_78": 0
    }
    for i in range(MIN_BARS, len(bars)):
        r = analyze(bars[:i+1], min_score=0)
        if not r:
            continue
        f = r["factors"]
        counts["evaluated"] += 1
        side = r["candidate_side"]
        is_buy = side == "BUY"
        trend = f["trend_gate"]
        if trend:
            counts["bull_trend" if is_buy else "bear_trend"] += 1
        trigger = f["trigger_gate"]
        candle = f["candle_gate"]
        reversal = f["reversal_gate"]
        if trigger:
            counts["bos_or_sweep"] += 1
        if candle:
            counts["displacement_candle"] += 1
        if trend and trigger and candle:
            counts["trend_trigger_candle"] += 1
        if reversal:
            counts["reversal_confirmation"] += 1
        for threshold in (65, 70, 75, 78):
            if r["score"] >= threshold:
                counts[f"score_ge_{threshold}"] += 1
        if f["stop_gate"]:
            counts["risk_within_limit"] += 1
        if f["rr_gate"]:
            counts["rr_pass"] += 1
        accepted = analyze(bars[:i+1], min_score=MIN_SCORE)
        if accepted and accepted["side"]:
            counts["accepted_at_78"] += 1
    sweeps = {}
    for threshold in (65, 70, 75, 78):
        result = run_quant_backtest(bars, cost_r=cost_r, min_score=threshold)
        sweeps[str(threshold)] = {
            "trades": result["trades"], "wins": result["wins"],
            "losses": result["losses"], "win_rate": result["win_rate"],
            "net_r": result["net_r"], "profit_factor": result["profit_factor"],
            "max_drawdown_r": result["max_drawdown_r"],
            "by_side": result["by_side"]
        }
    split = max(MIN_BARS + 1, int(len(bars) * 0.70))
    ins = run_quant_backtest(bars[:split], cost_r=cost_r, min_score=MIN_SCORE)
    oos = run_quant_backtest(bars[split-MIN_BARS:], cost_r=cost_r, min_score=MIN_SCORE)
    return {
        "counts": counts, "threshold_sweep": sweeps,
        "walk_forward": {
            "in_sample_bars": ins["bars"], "in_sample_trades": ins["trades"],
            "in_sample_net_r": ins["net_r"], "in_sample_pf": ins["profit_factor"],
            "out_sample_bars": oos["bars"], "out_sample_trades": oos["trades"],
            "out_sample_net_r": oos["net_r"], "out_sample_pf": oos["profit_factor"]
        },
        "note": "Threshold sweep is diagnostic only; live MIN_SCORE remains unchanged. Evidence counts overlap."
    }
