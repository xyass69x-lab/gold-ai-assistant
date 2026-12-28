"""Free research adapters for YASS MATH FLOW.

Dukascopy tick quote volumes are displayed bid/ask liquidity, NOT executed trade
volume or aggressor-side CVD. CME daily volume/OI is futures context, not intraday
order flow. These feeds are research-only and never alter the live signal engine.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import re
import subprocess
import tempfile
from pathlib import Path

import requests
from pypdf import PdfReader

DUKASCOPY_TIMEOUT = 180
CME_BULLETIN_URL = (
    "https://www.cmegroup.com/daily_bulletin/current/"
    "Section02B_Summary_Volume_And_Open_Interest_Metals_Futures_And_Options.pdf"
)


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
            "csv_files": len(files),
            "classification": "Bid/Ask displayed quote-volume imbalance; NOT executed trade delta/CVD",
        }


def fetch_cme_gold_daily() -> dict:
    """Parse the public CME daily Metals Futures & Options bulletin PDF."""
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; YASS-MATH-FLOW research)",
        "Accept": "application/pdf,*/*",
        "Referer": "https://www.cmegroup.com/market-data/daily-bulletin.html",
    }
    try:
        response = requests.get(CME_BULLETIN_URL, headers=headers, timeout=35)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise RuntimeError(f"تعذر تنزيل تقرير CME الرسمي: {str(exc)[:180]}")
    if not response.content.startswith(b"%PDF"):
        raise RuntimeError("رابط CME لم يرجع ملف PDF صالحاً")
    try:
        reader = PdfReader(io.BytesIO(response.content))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception as exc:
        raise RuntimeError(f"تعذر قراءة PDF من CME: {str(exc)[:150]}")
    normalized = re.sub(r"[ \t]+", " ", text.replace("\u00a0", " "))
    # The report's summary row is explicitly identified as GC COMEX GOLD FUTURES.
    match = re.search(
        r"GC\s+COMEX\s+GOLD\s+FUTURES\s+([\d,]+)\s+([\d,]+)?\s*"
        r"([\d,]+)?\s+([\d,]+)\s+([\d,]+)\s*([+-][\d,]+)?",
        normalized,
        re.IGNORECASE,
    )
    if not match:
        # A line-based fallback handles PDF extraction that inserts line breaks.
        lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
        row = next((line for line in lines if re.search(
            r"GC\s+COMEX\s+GOLD\s+FUTURES", line, re.I)), None)
        if not row:
            raise RuntimeError("التقرير وصل، لكن صف GC COMEX GOLD FUTURES غير موجود أو تغير تنسيقه")
        values = re.findall(r"(?<![A-Za-z])[+-]?[\d,]+", row)
        if len(values) < 3:
            raise RuntimeError("صف الذهب موجود لكن حقول Volume/OI غير مكتملة")
        raw = values
    else:
        raw = [value for value in match.groups() if value]
    numbers = [int(value.replace(",", "").replace("+", "")) for value in raw]
    # The PDF's summary row contains product-level volume/OI fields. Preserve
    # the raw row values and avoid assigning a field if the PDF layout is ambiguous.
    return {
        "source": "CME COMEX Gold Futures — Daily Bulletin",
        "status": "ok",
        "trade_date": next((m.group(1) for m in re.finditer(
            r"(?:Trade Date|Date)\s*:?\s*([A-Za-z]{3,9},?\s+\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})",
            text, re.I)), None),
        "row_values": numbers,
        "row_text": next((re.sub(r"\s+", " ", line).strip() for line in text.splitlines()
                          if re.search(r"GC\s+COMEX\s+GOLD\s+FUTURES", line, re.I)), None),
        "report_url": CME_BULLETIN_URL,
        "classification": "Daily COMEX futures volume/OI context; not intraday spot delta",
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
