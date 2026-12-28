"""Free research adapters for YASS MATH FLOW.

Dukascopy tick quote volumes are displayed bid/ask liquidity, NOT executed trade
volume or aggressor-side CVD. A-Share provides daily COMEX futures context, not
intraday order flow. These feeds are research-only and never alter the live signal engine.
"""
from __future__ import annotations

import csv
import datetime as dt
import re
import subprocess
import tempfile
from pathlib import Path

import requests

DUKASCOPY_TIMEOUT = 180

def fetch_dukascopy_ticks(days: int = 1) -> dict:
    """Download a short recent XAUUSD tick sample via the free dukascopy-node CLI."""
    if not 1 <= days <= 3:
        raise ValueError("اختبار Dukascopy محدود من يوم إلى 3 أيام لتجنب تنزيل ضخم")
    today = dt.datetime.now(dt.timezone.utc).date()
    end = today
    start = end - dt.timedelta(days=max(days + 2, 3))
    with tempfile.TemporaryDirectory(prefix="mathflow_duka_") as tmp:
        cmd = [
            "dukascopy-node", "-i", "xauusd", "-from", start.isoformat(),
            "-to", end.isoformat(), "-t", "tick", "-f", "csv", "-v",
            "--directory", tmp, "--file-name", "xauusd_ticks",
            "--batch-size", "3", "--batch-pause", "1200", "--retries", "2",
        ]
        try:
            run = subprocess.run(cmd, capture_output=True, text=True,
                                 timeout=DUKASCOPY_TIMEOUT, check=False)
        except FileNotFoundError:
            raise RuntimeError("أداة Dukascopy غير مثبتة في بيئة التشغيل")
        except subprocess.TimeoutExpired:
            raise RuntimeError("انتهت مهلة تنزيل بيانات Dukascopy")
        if run.returncode != 0:
            detail = (run.stderr or run.stdout or "فشل التنزيل")[-500:]
            raise RuntimeError("Dukascopy: " + detail)
        files = sorted(Path(tmp).glob("*.csv"))
        if not files:
            raise RuntimeError("Dukascopy لم يرجع ملف CSV")
        count = 0
        spread_sum = bid_vol_sum = ask_vol_sum = 0.0
        first_ts = last_ts = None
        previous_mid = None
        uptick_weight = downtick_weight = flat_weight = 0.0
        delta_proxy = 0.0
        liquidity_by_price = {}
        for file_path in files:
            with file_path.open(newline="", encoding="utf-8") as fh:
                reader = csv.DictReader(fh)
                required = {"timestamp", "askPrice", "bidPrice", "askVolume", "bidVolume"}
                if not required.issubset(set(reader.fieldnames or [])):
                    raise RuntimeError("تنسيق Dukascopy غير متوقع؛ أوقفنا الحساب")
                for row in reader:
                    try:
                        ts = int(float(row["timestamp"]))
                        ask = float(row["askPrice"])
                        bid = float(row["bidPrice"])
                        av = max(0.0, float(row["askVolume"]))
                        bv = max(0.0, float(row["bidVolume"]))
                        if ask <= 0 or bid <= 0 or ask < bid:
                            continue
                    except (TypeError, ValueError):
                        continue
                    count += 1
                    spread_sum += ask - bid
                    ask_vol_sum += av
                    bid_vol_sum += bv
                    mid = (ask + bid) / 2.0
                    weight = (av + bv) / 2.0
                    if previous_mid is not None:
                        if mid > previous_mid:
                            uptick_weight += weight
                            delta_proxy += weight
                        elif mid < previous_mid:
                            downtick_weight += weight
                            delta_proxy -= weight
                        else:
                            flat_weight += weight
                    previous_mid = mid
                    # Aggregate displayed quote size into coarse $0.10 price bins.
                    price_bin = round(mid * 10) / 10.0
                    bucket = liquidity_by_price.setdefault(price_bin, [0.0, 0.0])
                    bucket[0] += bv
                    bucket[1] += av
                    first_ts = ts if first_ts is None else min(first_ts, ts)
                    last_ts = ts if last_ts is None else max(last_ts, ts)
        if not count:
            raise RuntimeError("Dukascopy لم يوفر ticks صالحة للفترة")
        total = ask_vol_sum + bid_vol_sum
        imbalance = ((bid_vol_sum - ask_vol_sum) / total * 100.0) if total else None
        directional_total = uptick_weight + downtick_weight
        tick_pressure = ((uptick_weight - downtick_weight) / directional_total * 100.0) if directional_total else None
        top_liquidity = sorted(
            ({"price": price, "bid_size": values[0], "ask_size": values[1],
              "total_size": values[0] + values[1]} for price, values in liquidity_by_price.items()),
            key=lambda x: x["total_size"], reverse=True
        )[:5]
        return {
            "source": "Dukascopy XAUUSD ticks",
            "status": "ok",
            "sample_days": days,
            "ticks": count,
            "avg_spread": spread_sum / count,
            "bid_quote_volume": bid_vol_sum,
            "ask_quote_volume": ask_vol_sum,
            "quote_liquidity_imbalance_pct": imbalance,
            "tick_pressure_pct": tick_pressure,
            "uptick_quote_weight": uptick_weight,
            "downtick_quote_weight": downtick_weight,
            "flat_quote_weight": flat_weight,
            "delta_proxy": delta_proxy,
            "delta_proxy_label": "tick-direction quote-size proxy; not executed trade delta",
            "top_liquidity_levels": top_liquidity,
            "first_timestamp_ms": first_ts,
            "last_timestamp_ms": last_ts,
            "csv_files": len(files),
            "classification": "Bid/Ask displayed quote-volume imbalance; NOT executed trade delta/CVD",
        }


def fetch_ashare_gold_daily(count: int = 5) -> dict:
    """Fetch free daily COMEX Gold futures bars including volume and open interest."""
    url = "https://api.ashareapi.com/v1/kline"
    try:
        response = requests.get(
            url,
            params={"code": "fuGC", "period": "day", "count": max(1, min(count, 30))},
            headers={"Accept": "application/json", "User-Agent": "YASS-MATH-FLOW research"},
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError(f"A-Share API: {str(exc)[:180]}")
    if not isinstance(payload, dict) or payload.get("ok") is False:
        raise RuntimeError("A-Share API أعاد استجابة غير ناجحة أو غير متوقعة")
    rows = payload.get("data")
    if isinstance(rows, dict):
        rows = rows.get("items") or rows.get("list") or rows.get("rows")
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("A-Share API لم يرجع صفوف Gold Futures")
    normalized = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            date = str(row.get("date") or row.get("datetime") or "")
            close = float(row.get("last", row.get("close")))
            volume = float(row["volume"])
            oi = float(row.get("openInterest", row.get("open_interest")))
            if not date or close <= 0 or volume < 0 or oi < 0:
                continue
        except (KeyError, TypeError, ValueError):
            continue
        normalized.append({
            "date": date, "close": close, "volume": volume, "open_interest": oi
        })
    if not normalized:
        raise RuntimeError("A-Share API لم يوفر حقول date/last/volume/openInterest صالحة")
    normalized.sort(key=lambda x: x["date"])
    latest = normalized[-1]
    return {
        "source": "A-Share Data API — COMEX Gold Futures (fuGC)",
        "status": "ok",
        "instrument": "COMEX GC futures; not spot XAUUSD",
        "frequency": "daily",
        "rows": len(normalized),
        "latest": latest,
        "sample": normalized,
        "api_source": payload.get("source"),
        "tier": payload.get("tier"),
        "endpoint": url,
        "classification": "Daily futures volume and open interest; not intraday aggressor delta/CVD",
    }


def run_free_source_check() -> dict:
    """Run free research feeds; return partial successes without hiding failures."""
    results = {}
    for key, fn in (
        ("dukascopy", lambda: fetch_dukascopy_ticks(days=1)),
        ("ashare", fetch_ashare_gold_daily),
    ):
        try:
            results[key] = fn()
        except Exception as exc:
            results[key] = {"status": "error", "error": str(exc)}
    results["research_only"] = True
    results["live_engine_changed"] = False
    return results
