"""Non-executing harmonic/ICT diagnostics. Closed candles only."""
RATIOS = {
    "Gartley": (0.618, 0.786), "Bat": (0.382, 0.886),
    "Alt Bat": (0.382, 1.13), "Crab": (0.618, 1.618),
    "Deep Crab": (0.886, 1.618), "Butterfly": (0.786, 1.27),
}
def analyze(bars):
    # Require confirmed alternating pivots; never use the forming candle.
    if len(bars) < 30:
        return {"status": "insufficient_data"}
    b = bars[:-1]
    pivots = []
    for i in range(2, len(b)-2):
        w = b[i-2:i+3]
        for kind, key, fn in (("H","high",max),("L","low",min)):
            v = float(b[i][key])
            if v != fn(float(x[key]) for x in w):
                continue
            p = (kind, v, b[i]["timestamp"])
            if pivots and pivots[-1][0] == kind:
                if (kind == "H" and v > pivots[-1][1]) or (kind == "L" and v < pivots[-1][1]):
                    pivots[-1] = p
            else:
                pivots.append(p)
    last, prev = b[-1], b[-2]
    ict = {}
    for side in ("BUY", "SELL"):
        sweep = (last["low"] < prev["low"] and last["close"] > prev["low"]) if side == "BUY" else (last["high"] > prev["high"] and last["close"] < prev["high"])
        fvg = last["low"] > b[-3]["high"] if side == "BUY" else last["high"] < b[-3]["low"]
        ict[side] = {"liquidity_sweep": bool(sweep), "fair_value_gap": bool(fvg)}
    if len(pivots) < 5:
        return {"status": "no_confirmed_pattern", "ict": ict}
    p = pivots[-5:]
    x,a,bb,c,d = [v[1] for v in p]
    xa = abs(a-x)
    if not xa or not abs(a-bb) or not abs(bb-c):
        return {"status": "invalid_geometry"}
    ab = abs(a-bb)/xa
    bc = abs(bb-c)/abs(a-bb)
    ad = abs(a-d)/xa
    names = [name for name,(r,s) in RATIOS.items()
             if abs(ab-r) <= .035 and abs(ad-s) <= .05 and .35 <= bc <= .90]
    side = "BUY" if p[-1][0] == "L" else "SELL"
    # ICT evidence: closed-candle liquidity sweep and three-candle imbalance.
    last, prev = b[-1], b[-2]
    sweep = (last["low"] < prev["low"] and last["close"] > prev["low"]) if side == "BUY" else (last["high"] > prev["high"] and last["close"] < prev["high"])
    fvg = b[-1]["low"] > b[-3]["high"] if side == "BUY" else b[-1]["high"] < b[-3]["low"]
    return {"status":"confirmed_geometry" if names else "no_confirmed_pattern",
            "patterns":names, "side":side, "ratios":{"AB_XA":round(ab,4),"BC_AB":round(bc,4),"AD_XA":round(ad,4)},
            "ict":ict, "D":d, "pivot_time":p[-1][2], "liquidity_sweep":bool(sweep),
            "fair_value_gap":bool(fvg), "mode":"diagnostic_only"}
