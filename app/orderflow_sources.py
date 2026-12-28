"""Free research adapters for YASS MATH FLOW.

Dukascopy tick quote volumes are displayed bid/ask liquidity, NOT executed trade
volume or aggressor-side CVD. CME daily volume/OI is futures context, not intraday
order flow. These feeds are research-only and never alter the live signal engine.
"""
from __future__ import annotations

import csv
import datetime as dt
import html
import os
import re
import subprocess
import tempfile
from html.parser import HTMLParser
from pathlib import Path

import requests

DUKASCOPY_TIMEOUT = 180
CME_URL = "https://www.cmegroup.com/markets/metals/precious/gold/volume.html"


def _previous_weekday(day: dt.date) -> dt.date:
    while day.weekday() >= 5:
        day -= dt.timedelta(days=1)
    return day


def fetch_dukascopy_ticks(days: int = 1) -> dict:
    """Download a short recent XAUUSD tick sample via the free dukascopy-node CLI."""
    if not 1 <= days <= 3:
        raise ValueError("اختبار Dukascopy محدود من يوم إلى 3 أيام لتجنب تنزيل ضخم")
    today = dt.datetime.now(dt.timezone.utc).date()
    end = today
    # Include weekend gaps so the range contains the latest completed trading day.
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
        files = list(Path(tmp).glob("*.csv"))
        if not files:
            raise RuntimeError("Dukascopy لم يرجع ملف CSV")
        count = 0
        spread_sum = 0.0
        bid_vol_sum = 0.0
        ask_vol_sum = 0.0
        first_ts = last_ts = None
        with files[0].open(newline="", encoding="utf-8") as fh:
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
                first_ts = ts if first_ts is None else min(first_ts, ts)
                last_ts = ts if last_ts is None else max(last_ts, ts)
        if not count:
            raise RuntimeError("Dukascopy لم يوفر ticks صالحة للفترة")
        total = ask_vol_sum + bid_vol_sum
        imbalance = ((bid_vol_sum - ask_vol_sum) / total * 100.0) if total else None
        return {
            "source": "Dukascopy XAUUSD ticks",
            "status": "ok",
            "sample_days": days,
            "ticks": count,
            "avg_spread": spread_sum / count,
            "bid_quote_volume": bid_vol_sum,
            "ask_quote_volume": ask_vol_sum,
            "quote_liquidity_imbalance_pct": imbalance,
            "first_timestamp_ms": first_ts,
            "last_timestamp_ms": last_ts,
            "classification": "Bid/Ask displayed quote-volume imbalance; NOT executed trade delta/CVD",
        }


class _TableParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if self.row:
                self.rows.append(self.row)
            self.row = None


def fetch_cme_gold_daily() -> dict:
    """Read public CME Gold futures daily volume/OI page; no account/API key."""
    try:
        response = requests.get(CME_URL, headers={"User-Agent": "Mozilla/5.0 YASS-MATH-FLOW research"},
                                timeout=25)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise RuntimeError(f"تعذر الوصول إلى صفحة CME: {str(exc)[:180]}")
    parser = _TableParser()
    parser.feed(response.text)
    rows = parser.rows
    candidates = []
    for row in rows:
        joined = " | ".join(row)
        if re.search(r"Gold Futures", joined, re.I) or re.search(r"100[- ]Ounce Gold", joined, re.I):
            candidates.append(row)
    if not candidates:
        # The public CME page sometimes renders values in embedded markup; don't
        # fabricate values when its table structure changes.
        title = re.search(r"<title[^>]*>(.*?)</title>", response.text, re.I | re.S)
        raise RuntimeError("لم أستطع تحديد صف Gold في جدول CME؛ " +
                           (html.unescape(title.group(1)).strip() if title else "تغير تنسيق الصفحة"))
    row = candidates[0]
    numbers = []
    for cell in row:
        cleaned = cell.replace(",", "").replace("+", "").strip()
        if re.fullmatch(r"-?\d+(?:\.\d+)?", cleaned):
            numbers.append(float(cleaned))
    return {
        "source": "CME COMEX Gold Futures",
        "status": "ok",
        "row": row,
        "numeric_fields": numbers,
        "classification": "Daily futures volume/open-interest context; not intraday trade delta",
        "page_url": CME_URL,
    }


def run_free_source_check() -> dict:
    """Run both source checks; return partial successes without hiding failures."""
    results = {}
    try:
        results["dukascopy"] = fetch_dukascopy_ticks(days=1)
    except Exception as exc:
        results["dukascopy"] = {"status": "error", "error": str(exc)}
    try:
        results["cme"] = fetch_cme_gold_daily()
    except Exception as exc:
        results["cme"] = {"status": "error", "error": str(exc)}
    results["research_only"] = True
    results["live_engine_changed"] = False
    return results
