"""Independent Twelve Data history loader for the GTC Structure backtest."""
from __future__ import annotations
import os, math
from datetime import datetime, timezone
import requests

API_URL = "https://api.twelvedata.com/time_series"
SYMBOL = "XAU/USD"
HEADERS = {"User-Agent": "GoldAIAssistant-GTC-Research/1.0", "Accept": "application/json"}

def _fetch(interval: str, minimum: int):
    key = os.getenv("TWELVE_DATA_API_KEY", "").strip()
    if not key:
        raise RuntimeError("TWELVE_DATA_API_KEY غير مضبوط في إعدادات Render")
    response = requests.get(API_URL, params={
        "symbol": SYMBOL, "interval": interval, "outputsize": 5000,
        "timezone": "UTC", "apikey": key,
    }, headers=HEADERS, timeout=(10, 45))
    if response.status_code == 429:
        raise RuntimeError("Twelve Data وصل إلى حد الطلبات (429). انتظر تجدد الحصة ثم أعد المحاولة.")
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("status") == "error" or payload.get("code"):
        detail = payload.get("message", "استجابة غير صالحة") if isinstance(payload, dict) else "استجابة غير صالحة"
        raise RuntimeError(f"Twelve Data {interval}: {str(detail)[:180]}")
    bars, seen = [], set()
    for row in payload.get("values", []):
        try:
            stamp = int(datetime.fromisoformat(str(row["datetime"]).replace("Z","+00:00")).replace(tzinfo=timezone.utc) .timestamp()) if False else int(datetime.strptime(row["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
            op, hi, lo, cl = (float(row[k]) for k in ("open","high","low","close"))
            if not all(math.isfinite(v) and v > 0 for v in (op,hi,lo,cl)) or hi < max(op,cl,lo) or lo > min(op,cl,hi) or stamp in seen:
                continue
            seen.add(stamp)
            bars.append({"timestamp":stamp,"open":op,"high":hi,"low":lo,"close":cl,"volume":row.get("volume")})
        except (KeyError,TypeError,ValueError,OverflowError):
            continue
    bars.sort(key=lambda x:x["timestamp"])
    seconds = {"5min":300,"15min":900,"1h":3600}[interval]
    now = datetime.now(timezone.utc).timestamp()
    bars = [b for b in bars if b["timestamp"] + seconds <= now]
    if len(bars) < minimum:
        raise RuntimeError(f"بيانات {interval} المغلقة غير كافية: {len(bars)} (المطلوب {minimum})")
    return bars

def fetch_gtc_history():
    m5 = _fetch("5min", 500)
    m15 = _fetch("15min", 100)
    h1 = _fetch("1h", 55)
    return {"symbol":"XAUUSD","source":"Twelve Data XAU/USD historical OHLC (UTC)","m5":m5,"m15":m15,"h1":h1}
