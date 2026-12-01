import os
from datetime import datetime, timezone, timedelta

def parse_time(value):
    d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if d.tzinfo is None:
        raise ValueError("timezone required")
    return d.astimezone(timezone.utc)

def confirmation(signal, data):
    """Check the direction of the latest closed M5 candle.
    Each strategy keeps its own setup confirmation: MTF breakout, structure
    swing break, or scalp EMA rejection. Avoid a second 20-bar breakout gate.
    """
    side = str(signal.get("side", "")).upper()
    bars = data.get("m5", [])
    if side not in ("BUY", "SELL") or len(bars) < 2:
        return False, "insufficient_m5"
    closed = bars[-1]
    close = float(closed["close"])
    op = float(closed["open"])
    ok = close > op if side == "BUY" else close < op
    return ok, "m5_directional_close" if ok else "m5_candle_direction_mismatch"

def news_guard(now=None):
    # Calendar must be supplied by an operator or external integration.
    # Format: UTC ISO timestamps, impact high, currency USD.
    import json
    raw = os.getenv("NEWS_CALENDAR_JSON", "")
    if not raw:
        return True, "calendar_not_configured"
    try:
        events = json.loads(raw)
        now = now or datetime.now(timezone.utc)
        for e in events:
            if e.get("currency") != "USD" or e.get("impact") != "high":
                continue
            delta = abs((parse_time(e["time"]) - now).total_seconds())
            if delta <= 1800:
                return False, "high_impact_usd_news"
        return True, "calendar_checked"
    except (ValueError, TypeError, KeyError):
        return True, "calendar_invalid"

def data_quality(snapshot):
    age = snapshot.get("candle_age_seconds")
    if age is None:
        return "unknown"
    return "stale" if float(age) > 900 else "fresh"
