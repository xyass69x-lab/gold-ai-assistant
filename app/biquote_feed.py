"""BiQuote public OHLC fallback for XAUUSD (no API key required)."""
from datetime import datetime, timezone

import requests

BASE_URL = "https://biquote.io/api"
TIMEFRAME_SECONDS = {"5min": 300, "30min": 1800}
MIN_FALLBACK_BARS = 100


def fetch_closed_and_current(interval):
    """Fetch BiQuote OHLC and normalize it to the live engines' candle schema."""
    if interval not in TIMEFRAME_SECONDS:
        raise ValueError("Unsupported BiQuote interval: " + str(interval))
    seconds = TIMEFRAME_SECONDS[interval]
    bi_interval = "5m" if interval == "5min" else "30m"
    response = requests.get(
        f"{BASE_URL}/XAUUSD/ohlc",
        params={"interval": bi_interval, "limit": 1000},
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json()
    bars = payload.get("bars") if isinstance(payload, dict) else None
    if not isinstance(bars, list):
        raise RuntimeError("BiQuote response missing bars")
    now = int(datetime.now(timezone.utc).timestamp())
    rows = {}
    for item in bars:
        try:
            stamp = datetime.fromisoformat(
                str(item["openTime"]).replace("Z", "+00:00")
            ).timestamp()
            ts = int(stamp)
            op, hi, lo, cl = [
                float(item[k]) for k in ("open", "high", "low", "close")
            ]
            if min(op, hi, lo, cl) <= 0 or hi < max(op, lo, cl) or lo > min(op, hi, cl):
                continue
            rows[ts] = {
                "timestamp": ts, "open": op, "high": hi,
                "low": lo, "close": cl,
            }
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    ordered = [rows[k] for k in sorted(rows)]
    open_stamps = set()
    for item in bars:
        if item.get("isOpen") is True and item.get("openTime"):
            try:
                stamp = datetime.fromisoformat(
                    str(item["openTime"]).replace("Z", "+00:00")
                ).timestamp()
                open_stamps.add(int(stamp))
            except (TypeError, ValueError, OverflowError):
                continue
    current = next((bar for bar in reversed(ordered) if bar["timestamp"] in open_stamps), None)
    closed = [
        bar for bar in ordered
        if bar["timestamp"] + seconds <= now and bar["timestamp"] not in open_stamps
    ]
    if len(closed) < MIN_FALLBACK_BARS:
        raise RuntimeError(
            f"BiQuote {bi_interval} history insufficient: {len(closed)} closed bars"
        )
    if current is None:
        raise RuntimeError(f"BiQuote {bi_interval} current forming candle unavailable")
    age = now - current["timestamp"]
    if age < 0 or age > seconds * 2:
        raise RuntimeError(f"BiQuote {bi_interval} feed is stale ({age}s)")
    return closed, current
