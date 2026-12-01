"""Read-only audit helpers. No signal or order side effects."""
from datetime import datetime, timezone

def trade_r(row):
    entry, stop = float(row["entry"]), float(row["stop_loss"])
    risk = abs(entry-stop)
    if not risk:
        return None
    status = row["status"]
    if status == "STOP_LOSS":
        return -1.0
    if status in ("TP2_HIT", "BREAKEVEN"):
        t1 = row.get("take_profit_1")
        t2 = row.get("take_profit")
        if not t1:
            return abs(float(t2)-entry)/risk if status == "TP2_HIT" else 0.0
        return (abs(float(t1)-entry) +
                (abs(float(t2)-entry) if status == "TP2_HIT" else 0.0))/(2*risk)
    return None

def audit(rows):
    values = [v for row in rows if (v := trade_r(row)) is not None]
    equity = peak = drawdown = 0.0
    for v in values:
        equity += v
        peak = max(peak, equity)
        drawdown = max(drawdown, peak-equity)
    return {"closed": len(values), "net_r": round(equity, 4),
            "max_drawdown_r": round(drawdown, 4),
            "open": sum(r["status"] in ("OPEN", "TP1_HIT") for r in rows)}

def freshness(timestamp, now=None):
    dt = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("timezone required")
    return max(0, ((now or datetime.now(timezone.utc))-dt).total_seconds())
