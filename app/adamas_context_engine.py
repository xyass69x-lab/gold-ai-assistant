"""Research-only ADAMAS 0.1 rule engine. OHLC proxies only; never imported by live signals."""
from __future__ import annotations
from datetime import datetime, timezone
from statistics import mean


def _atr(bars, period=14):
    if len(bars) < period + 1: return None
    trs=[]
    for i,b in enumerate(bars):
        p=bars[i-1]["close"] if i else b["close"]
        trs.append(max(b["high"]-b["low"],abs(b["high"]-p),abs(b["low"]-p)))
    return mean(trs[-period:])


def _aggregate(bars, factor):
    """Aggregate only complete, clock-aligned M30 groups (factor=2 H1, 8 H4).

    Twelve Data timestamps are M30 candle-open UTC timestamps. Grouping by
    array offset can shift H1/H4 boundaries when the sample starts mid-cycle.
    """
    if factor <= 0:
        return []
    buckets = {}
    for bar in bars:
        ts = int(bar["timestamp"])
        bucket_start = (ts // (1800 * factor)) * (1800 * factor)
        buckets.setdefault(bucket_start, []).append(bar)
    out = []
    for start in sorted(buckets):
        chunk = sorted(buckets[start], key=lambda x: x["timestamp"])
        expected = [start + 1800 * k for k in range(factor)]
        actual = [int(x["timestamp"]) for x in chunk]
        if actual != expected:
            continue
        out.append({
            "timestamp": start,
            "open": chunk[0]["open"],
            "high": max(x["high"] for x in chunk),
            "low": min(x["low"] for x in chunk),
            "close": chunk[-1]["close"],
        })
    return out


def _pivots(bars,left=2,right=2):
    hs=[]; ls=[]
    for c in range(left+right,len(bars)):
        p=c-right; w=bars[p-left:p+right+1]; x=bars[p]
        if all(x["high"]>=v["high"] for j,v in enumerate(w) if j!=left):
            hs.append({"index":p,"confirmed_at":c,"price":x["high"]})
        if all(x["low"]<=v["low"] for j,v in enumerate(w) if j!=left):
            ls.append({"index":p,"confirmed_at":c,"price":x["low"]})
    return hs,ls


def _confirmed_pivots(bars,left=2,right=2):
    """Backward-compatible alias used by the existing no-lookahead tests."""
    return _pivots(bars,left,right)


def _bias(bars):
    h,l=_pivots(bars)
    if len(h)<2 or len(l)<2: return "NEUTRAL",h,l
    up=h[-1]["price"]>h[-2]["price"] and l[-1]["price"]>l[-2]["price"]
    dn=h[-1]["price"]<h[-2]["price"] and l[-1]["price"]<l[-2]["price"]
    return ("BUY" if up and not dn else "SELL" if dn and not up else "NEUTRAL"),h,l


def _strong(b,d):
    span=max(b["high"]-b["low"],1e-12); body=abs(b["close"]-b["open"])
    pos=(b["close"]-b["low"])/span
    return body/span>=.5 and ((d=="BUY" and b["close"]>b["open"] and pos>=.68) or
       (d=="SELL" and b["close"]<b["open"] and pos<=.32))


def _vidm(bars,d):
    """Three observable VIDM patterns described by ADAMAS; return latest valid candle index."""
    found=[]
    for i in range(1,len(bars)-1):
        a,b,c=bars[i-1],bars[i],bars[i+1]
        if d=="BUY":
            # Bull trend: sweep prior low without close below, then break sweep candle high.
            if b["low"]<a["low"] and b["close"]>=a["low"] and c["high"]>b["high"]: found.append(i)
        else:
            if b["high"]>a["high"] and b["close"]<=a["high"] and c["low"]<b["low"]: found.append(i)
    return found[-1] if found else None


def _liquidity_levels(bars,hs,ls):
    # Equal/uneven highs and lows plus confirmed swing levels; all past-only.
    levels=[]
    for arr,kind in ((hs,"buy_side"),(ls,"sell_side")):
        if len(arr)>=2:
            a,b=arr[-2],arr[-1]
            tol=max(abs(b["price"])*0.00015,1e-8)
            levels.append({"kind":kind,"price":b["price"],"equal":abs(a["price"]-b["price"])<=tol})
    return levels


def _zones(bars,bos_i,d,atr,sweep_extreme=None):
    zones=[]
    # OB: last opposing candle before displacement.
    for j in range(bos_i-1,max(0,bos_i-12),-1):
        b=bars[j]
        if (d=="BUY" and b["close"]<b["open"]) or (d=="SELL" and b["close"]>b["open"]):
            zones.append({"type":"OB","low":b["low"],"high":b["high"]}); break
    # FVG / imbalance.
    for j in range(max(2,bos_i-5),bos_i+1):
        a,c=bars[j-2],bars[j]
        if d=="BUY" and c["low"]>a["high"]:
            zones.append({"type":"IMB","low":a["high"],"high":c["low"]})
        if d=="SELL" and c["high"]<a["low"]:
            zones.append({"type":"IMB","low":c["high"],"high":a["low"]})
    # FIBO golden band 0.70–0.85 of post-raid impulse.
    origin=sweep_extreme if sweep_extreme is not None else (bars[max(0,bos_i-1)]["low"] if d=="BUY" else bars[max(0,bos_i-1)]["high"])
    extreme=bars[bos_i]["high"] if d=="BUY" else bars[bos_i]["low"]
    leg=(extreme-origin) if d=="BUY" else (origin-extreme)
    if leg>0:
        lo,hi=((extreme-.85*leg,extreme-.70*leg) if d=="BUY" else
               (extreme+.70*leg,extreme+.85*leg))
        zones.append({"type":"FIBO_70_85","low":min(lo,hi),"high":max(lo,hi)})
    # Flip / breaker / mitigation proxy: prior broken swing zone retested.
    broken=bars[bos_i-1] if bos_i>0 else bars[bos_i]
    zones.append({"type":"FZ_PROXY","low":broken["low"],"high":broken["high"]})
    zones.append({"type":"BB_PROXY" if d=="BUY" else "MB_PROXY","low":broken["low"],"high":broken["high"]})
    # Rejection block proxy: long wick at the retest.
    return zones


def _timeframe_alignment(direction, ltf_bias, mtf_bias, htf_bias, primary_structure):
    """Explain per-timeframe agreement without changing the entry gate."""
    result = {
        "ltf_matches": ltf_bias == direction,
        "h1_matches": mtf_bias == direction,
        "h4_matches": htf_bias == direction,
        "primary_structure_matches": primary_structure == direction,
        "h4_not_opposing": htf_bias in (direction, "NEUTRAL"),
    }
    result["matching_directional_timeframes"] = sum(
        (ltf_bias == direction, mtf_bias == direction, htf_bias == direction)
    )
    result["all_three_aligned"] = result["matching_directional_timeframes"] == 3
    return result


def analyze_adamas_context(bars,max_event_age=32):
    if len(bars)<100: return {"side":None,"phase":"INSUFFICIENT_HISTORY"}
    cur=bars[-1]; atr=_atr(bars)
    if not atr or atr<=0: return {"side":None,"phase":"INVALID_VOLATILITY"}
    bias,hs,ls=_bias(bars)
    h1_bars=_aggregate(bars,2)
    h4_bars=_aggregate(bars,8)
    htf_bias,_,_=_bias(h4_bars) if len(h4_bars)>=100 else ("NEUTRAL",[],[])
    mtf_bias,_,_=_bias(h1_bars) if len(h1_bars)>=100 else ("NEUTRAL",[],[])
    structure=bias if bias!="NEUTRAL" else mtf_bias if mtf_bias!="NEUTRAL" else htf_bias
    levels=_liquidity_levels(bars,hs,ls)
    sweep=None
    for i in range(max(20,len(bars)-max_event_age-25),len(bars)):
        prior=bars[max(0,i-24):i]
        if len(prior)<12: continue
        ph=max(x["high"] for x in prior); pl=min(x["low"] for x in prior); x=bars[i]
        if x["low"]<pl and x["close"]>pl: sweep={"direction":"BUY","index":i,"level":pl,"extreme":x["low"]}
        elif x["high"]>ph and x["close"]<ph: sweep={"direction":"SELL","index":i,"level":ph,"extreme":x["high"]}
    diag={"htf_bias":htf_bias,"mtf_bias":mtf_bias,"ltf_bias":bias,
          "primary_structure":structure,
          "htf_bars":len(h4_bars),"mtf_bars":len(h1_bars),
          "liquidity_levels":levels,"equal_unequal_liquidity":"equal/unequal swing proxy","atr":atr}
    if not sweep: return {"side":None,"phase":"WAIT_LIQUIDITY","diagnostics":diag}
    d=sweep["direction"]; age=len(bars)-1-sweep["index"]
    diag["sweep"]=sweep
    if age>max_event_age: return {"side":None,"phase":"SWEEP_EXPIRED","diagnostics":diag}
    vidm=_vidm(bars[:sweep["index"]+1],d)
    diag["vidm_index"]=vidm
    if vidm is None: return {"side":None,"phase":"WAIT_VIDM","diagnostics":diag}
    internal=None
    for j in range(max(5,sweep["index"]-8),sweep["index"]):
        if d=="BUY" and bars[j]["low"]<min(x["low"] for x in bars[max(0,j-4):j]): internal=j
        if d=="SELL" and bars[j]["high"]>max(x["high"] for x in bars[max(0,j-4):j]): internal=j
    diag["idmt_proxy_index"]=internal
    conflicts=[]
    # Preserve the original gate exactly: the selected primary structure
    # (LTF, else H1, else H4) and the H4 bias can block an entry.
    if structure not in (d,"NEUTRAL"):
        primary_source = "LTF_STRUCTURE" if bias!="NEUTRAL" else ("MTF_H1_FALLBACK" if mtf_bias!="NEUTRAL" else "HTF_H4_FALLBACK")
        conflicts.append(primary_source)
    if htf_bias not in (d,"NEUTRAL") and "HTF_H4" not in conflicts:
        conflicts.append("HTF_H4")
    if conflicts:
        diag["structure_conflict_reasons"]=conflicts
        diag["all_timeframe_biases"]={"ltf":bias,"h1":mtf_bias,"h4":htf_bias}
        return {"side":None,"phase":"CONFLICTING_STRUCTURE","diagnostics":diag}
    piv=hs if d=="BUY" else ls
    prior=[p for p in piv if p["confirmed_at"]<=sweep["index"]]
    if not prior:
        diag["bos_rejection_reason"]="NO_CONFIRMED_PRE_SWEEP_PIVOT"
        return {"side":None,"phase":"WAIT_BOS","diagnostics":diag}
    bos_level=prior[-1]["price"]; bos_i=None
    bos_checks={"level_break_seen":False,"strong_candle_seen":False,"atr_range_seen":False}
    for j in range(sweep["index"]+1,len(bars)):
        b=bars[j]
        broke=b["close"]>bos_level if d=="BUY" else b["close"]<bos_level
        if not broke: continue
        bos_checks["level_break_seen"]=True
        if not _strong(b,d): continue
        bos_checks["strong_candle_seen"]=True
        if b["high"]-b["low"]<.8*atr: continue
        bos_checks["atr_range_seen"]=True
        bos_i=j; break
    if bos_i is None:
        if not bos_checks["level_break_seen"]: reason="NO_CLOSE_BREAK"
        elif not bos_checks["strong_candle_seen"]: reason="BREAK_WITHOUT_STRONG_BODY"
        else: reason="BREAK_RANGE_BELOW_0_8_ATR"
        diag.update({"bos_level":bos_level,"bos_rejection_reason":reason,"bos_checks":bos_checks})
        return {"side":None,"phase":"WAIT_DISPLACEMENT_BOS","diagnostics":diag}
    if len(bars)-1-bos_i>max_event_age: return {"side":None,"phase":"BOS_EXPIRED","diagnostics":diag}
    zones=_zones(bars,bos_i,d,atr,sweep.get("extreme")); post=bars[bos_i+1:]
    if not post: return {"side":None,"phase":"WAIT_RETRACE","diagnostics":{**diag,"zones":zones}}
    touched=[]
    for z in zones:
        if any(x["low"]<=z["high"] and x["high"]>=z["low"] for x in post): touched.append(z["type"])
    if not touched: return {"side":None,"phase":"WAIT_RETRACE","diagnostics":{**diag,"zones":zones}}
    htf_blocked=False
    if h4_bars:
        ref=h4_bars[-1]
        htf_blocked=(d=="BUY" and cur["close"]<ref["open"] and ref["close"]<ref["open"]) or (d=="SELL" and cur["close"]>ref["open"] and ref["close"]>ref["open"])
    if htf_blocked: return {"side":None,"phase":"HTF_OPPOSING_ZONE","diagnostics":diag}
    if not _strong(cur,d): return {"side":None,"phase":"WAIT_TRIGGER","diagnostics":{**diag,"touched_zones":touched}}
    span=max(cur["high"]-cur["low"],1e-12); body=abs(cur["close"]-cur["open"])
    ifc_proxy=body/span>=.72 and span>=1.25*atr
    bcd_proxy=span>=2.0*atr
    wick=(cur["high"]-max(cur["open"],cur["close"])) if d=="SELL" else (min(cur["open"],cur["close"])-cur["low"])
    rjb_proxy=wick/span>=.35
    timeframe_alignment = _timeframe_alignment(d, bias, mtf_bias, htf_bias, structure)
    evidence={"htf_mtf_ltf_alignment":timeframe_alignment["all_three_aligned"],
      "valid_inducement_vidm":True,"internal_inducement_idmt":internal is not None,
      "liquidity_sweep":True,"bos_displacement":True,"ob_or_imbalance":bool(set(touched)&{"OB","IMB"}),
      "fibo_70_85":"FIBO_70_85" in touched,"flip_zone_proxy":"FZ_PROXY" in touched,
      "breaker_mitigation_proxy":bool(set(touched)&{"BB_PROXY","MB_PROXY"}),
      "rejection_block_proxy":rjb_proxy,"ifc_candle_proxy":ifc_proxy,"news_candle_bcd_proxy":bcd_proxy}
    score=round(100*sum(evidence.values())/len(evidence))
    entry=cur["close"]; risk=1.2*atr
    return {"side":d,"phase":"READY","entry":entry,"stop":entry-risk if d=="BUY" else entry+risk,
      "tp1":entry+2*risk if d=="BUY" else entry-2*risk,
      "tp2":entry+2.5*risk if d=="BUY" else entry-2.5*risk,"score":score,
      "candle_at":datetime.fromtimestamp(cur["timestamp"],timezone.utc).isoformat(),
      "diagnostics":{**diag,"bos_level":bos_level,"bos_index":bos_i,"zones":zones,
       "touched_zones":touched,"evidence":evidence,"timeframe_alignment":timeframe_alignment,
       "method_note":"IFC/BCD/OB/BB/MB/FZ/RJB are OHLC proxies, not verified institutional orders or news attribution."}}


def run_adamas_context_backtest(bars,cost_r=0.05,max_hold=24):
    if len(bars)<500: raise ValueError("تحتاج العينة إلى 500 شمعة M30 على الأقل")
    split=int(len(bars)*.70); trades=[]; phases={}; conflicts={}; bos_rejections={}; i=max(100,split)
    while i<len(bars)-1:
        r=analyze_adamas_context(bars[:i+1]); ph=r.get("phase","UNKNOWN"); phases[ph]=phases.get(ph,0)+1
        diag=r.get("diagnostics",{})
        for reason in diag.get("structure_conflict_reasons",[]):
            conflicts[reason]=conflicts.get(reason,0)+1
        reason=diag.get("bos_rejection_reason")
        if reason: bos_rejections[reason]=bos_rejections.get(reason,0)+1
        if r.get("side") not in ("BUY","SELL"): i+=1; continue
        d=r["side"]; ei=i+1; entry=bars[ei]["open"]; risk=1.2*diag["atr"]
        sl=entry-risk if d=="BUY" else entry+risk
        tp1=entry+2*risk if d=="BUY" else entry-2*risk
        tp2=entry+2.5*risk if d=="BUY" else entry-2.5*risk
        hit=False; end=min(len(bars)-1,ei+max_hold); net=None; outcome="TIME"
        for j in range(ei,end+1):
            b=bars[j]
            stop_hit=b["low"]<= (entry if hit else sl) if d=="BUY" else b["high"]>= (entry if hit else sl)
            one=b["high"]>=tp1 if d=="BUY" else b["low"]<=tp1
            two=b["high"]>=tp2 if d=="BUY" else b["low"]<=tp2
            if stop_hit: net=(1.0 if hit else -1.0)-cost_r; outcome="BE" if hit else "SL"; end=j; break
            if two: hit=True; net=2.25-cost_r; outcome="TP2"; end=j; break
            if one: hit=True
        if net is None:
            move=(bars[end]["close"]-entry)/risk if d=="BUY" else (entry-bars[end]["close"])/risk
            net=(1+.5*move if hit else move)-cost_r
        simulated_exit = sl if outcome=="SL" else entry if outcome=="BE" else tp2 if outcome=="TP2" else bars[end]["close"]
        trades.append({"side":d,"entry_time":bars[ei]["timestamp"],"exit_time":bars[end]["timestamp"],
          "tp1_hit":hit,"outcome":outcome,"net_r":net,"phase":ph,"score":r["score"],
          "entry":entry,"stop":sl,"tp1":tp1,"tp2":tp2,"exit_price":simulated_exit,
          "evidence":diag.get("evidence",{}),"timeframe_alignment":diag.get("timeframe_alignment",{}),
          "timeframe_biases":{"ltf":diag.get("ltf_bias","NEUTRAL"),
                              "h1":diag.get("mtf_bias","NEUTRAL"),
                              "h4":diag.get("htf_bias","NEUTRAL"),
                              "primary":diag.get("primary_structure","NEUTRAL")}})
        i=end+1
    wins=sum(t["net_r"] for t in trades if t["net_r"]>0); losses=abs(sum(t["net_r"] for t in trades if t["net_r"]<0))
    eq=peak=dd=0
    for t in trades:
        eq+=t["net_r"]; peak=max(peak,eq); dd=max(dd,peak-eq)
    counts={}
    timeframe_bias_counts = {
        frame: {bias: 0 for bias in ("BUY", "SELL", "NEUTRAL")}
        for frame in ("ltf", "h1", "h4", "primary")
    }
    alignment_counts = {
        "ltf_matches": 0, "h1_matches": 0, "h4_matches": 0,
        "primary_structure_matches": 0, "h4_not_opposing": 0,
        "all_three_aligned": 0, "matching_directional_timeframes_total": 0,
    }
    for t in trades:
        for k,v in t["evidence"].items(): counts[k]=counts.get(k,0)+int(bool(v))
        alignment = t.get("timeframe_alignment", {})
        for frame, bias_value in t.get("timeframe_biases", {}).items():
            if frame in timeframe_bias_counts and bias_value in timeframe_bias_counts[frame]:
                timeframe_bias_counts[frame][bias_value] += 1
        for key in ("ltf_matches", "h1_matches", "h4_matches",
                    "primary_structure_matches", "h4_not_opposing", "all_three_aligned"):
            alignment_counts[key] += int(bool(alignment.get(key, False)))
        alignment_counts["matching_directional_timeframes_total"] += int(
            alignment.get("matching_directional_timeframes", 0)
        )
    return {"bars":len(bars),"split_index":split,"oos_candles_evaluated":sum(phases.values()),
      "phase_counts":phases,"structure_conflict_reasons":conflicts,"bos_rejection_reasons":bos_rejections,
      "trades":trades,"oos_trades":len(trades),
      "tp1_success":sum(t["tp1_hit"] for t in trades),"losses_before_tp1":sum(t["outcome"]=="SL" for t in trades),
      "buy":sum(t["side"]=="BUY" for t in trades),"sell":sum(t["side"]=="SELL" for t in trades),
      "net_r":sum(t["net_r"] for t in trades),"profit_factor":wins/losses if losses else (99.0 if wins else None),
      "max_drawdown_r":dd,"evidence_pass_counts":counts,"timeframe_alignment_counts":alignment_counts,
      "timeframe_bias_counts":timeframe_bias_counts,
      "m30_gap_count":sum(1 for a,b in zip(bars,bars[1:]) if int(b["timestamp"])-int(a["timestamp"]) != 1800),
      "m30_first_timestamp":bars[0]["timestamp"],"m30_last_timestamp":bars[-1]["timestamp"],
      "method":"ADAMAS 0.1 proxies; clock-aligned completed H1/H4 aggregation; 70/30 chronological OOS; next-open; SL-first; TP1 2R 50%; TP2 2.5R; cost 0.05R"}
