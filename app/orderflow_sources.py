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
    normalized = text.replace("\u00a0", " ")
    row_match = re.search(
        r"GC\s+COMEX\s+GOLD\s+FUTURES([^\n]*)",
        normalized,
        re.IGNORECASE,
    )
    if not row_match:
        # Fallback for PDF extractors that wrap a table row over adjacent lines.
        flat = re.sub(r"\s+", " ", normalized)
        row_match = re.search(
            r"GC\s+COMEX\s+GOLD\s+FUTURES(.*?)(?=\b[A-Z]{2,4}\s+[A-Z].{0,45}\bFUTURES\b|$)",
            flat,
            re.IGNORECASE,
        )
    if not row_match:
        raise RuntimeError("التقرير وصل، لكن صف GC COMEX GOLD FUTURES غير موجود أو تغير تنسيقه")
    row_text = re.sub(r"\s+", " ", row_match.group(0)).strip()
    raw = re.findall(r"(?<![A-Za-z])[+-]?[\d,]+", row_match.group(1))
    if len(raw) < 4:
        raise RuntimeError("صف الذهب موجود لكن حقول Volume/OI غير مكتملة")
    numbers = [int(value.replace(",", "").replace("+", "")) for value in raw]
    bulletin_line = next((line for line in normalized.splitlines()
                          if "PG02B" in line and re.search(r"\b20\d{2}\b", line)), "")
    date_match = re.search(
        r"([A-Z][a-z]{2},?\s+\d{1,2}\s+[A-Z][a-z]{2}\s+20\d{2})",
        bulletin_line,
    )
    return {
        "source": "CME COMEX Gold Futures — Daily Bulletin",
        "status": "ok",
        "trade_date": date_match.group(1) if date_match else None,
        "row_values": numbers,
        "row_text": row_text[:700],
        "report_url": CME_BULLETIN_URL,
        "classification": "Daily COMEX futures volume/OI context; not intraday spot delta",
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
        ("cme", fetch_cme_gold_daily),
        ("ashare", fetch_ashare_gold_daily),
    ):
        try:
            results[key] = fn()
        except Exception as exc:
            results[key] = {"status": "error", "error": str(exc)}
    results["research_only"] = True
    results["live_engine_changed"] = False
    return results


class _CMEHTMLParser(__import__("html.parser", fromlist=["HTMLParser"]).HTMLParser):
    """Collect table rows and embedded script text without third-party parsers."""
    def __init__(self):
        super().__init__()
        self.rows = []
        self.scripts = []
        self._row = None
        self._cell = None
        self._in_script = False
        self._script = []

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []
        elif tag == "script":
            self._in_script = True
            self._script = []

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)
        if self._in_script:
            self._script.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None:
            self._row.append(" ".join(" ".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append(self._row)
            self._row = None
        elif tag == "script" and self._in_script:
            self.scripts.append("".join(self._script))
            self._in_script = False
            self._script = []


def _extract_cme_gold_row(html):
    parser = _CMEHTMLParser()
    parser.feed(html)
    for cells in parser.rows:
        joined = " | ".join(cells)
        if re.search(r"\bGold Futures\b", joined, re.IGNORECASE) and re.search(r"\bGC\b", joined):
            return cells
    # Some CME pages hydrate their tables from JSON embedded in script tags.
    scripts = "\n".join(parser.scripts)
    for match in re.finditer(r".{0,250}Gold Futures.{0,500}", scripts, re.IGNORECASE | re.DOTALL):
        fragment = re.sub(r"\s+", " ", match.group(0))
        if re.search(r"\bGC\b", fragment):
            return [fragment]
    return None


def fetch_cme_gold_daily() -> dict:
    """Read CME's public Daily Metals Volume/OI webpage; PDF is a fallback only."""
    urls = [
        "https://www.cmegroup.com/market-data/browse-data/metals-volume.html",
        "https://www.cmegroup.com/markets/metals",
    ]
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.cmegroup.com/markets/metals/precious",
    }
    errors = []
    for url in urls:
        try:
            response = requests.get(url, headers=headers, timeout=30)
            response.raise_for_status()
            html = response.text
            row = _extract_cme_gold_row(html)
            if not row:
                errors.append(f"{url}: الصفحة وصلت لكن صف Gold Futures لم يظهر في HTML")
                continue
            row_text = " | ".join(row)
            # Expected public table columns include Product, Clearing, Globex,
            # Exchange, Volume, Open Interest. Preserve labels and avoid guessing
            # if a dynamic page returns a different structure.
            numbers = re.findall(r"(?<![A-Za-z])[+-]?[\d,]+", row_text)
            values = [int(x.replace(",", "").replace("+", "")) for x in numbers]
            if len(values) < 2:
                errors.append(f"{url}: صف الذهب موجود لكن Volume/OI غير مكتمل")
                continue
            trade_date = None
            date_match = re.search(
                r"Trade Date:\s*([A-Za-z]+,?\s+\d{1,2}\s+[A-Za-z]+\s+20\d{2})",
                html, re.IGNORECASE
            )
            if date_match:
                trade_date = date_match.group(1)
            return {
                "source": "CME Daily Metals Volume and Open Interest webpage",
                "status": "ok",
                "trade_date": trade_date,
                "row_cells": row,
                "row_values": values,
                "row_text": row_text[:700],
                "report_url": url,
                "classification": "Daily COMEX Gold futures volume/OI context; not intraday spot delta",
                "data_note": "Values preserved in page order; field mapping is shown only when the table labels are present.",
            }
        except requests.RequestException as exc:
            errors.append(f"{url}: {str(exc)[:140]}")
    raise RuntimeError("تعذر جلب بيانات CME من صفحاتها العامة: " + " || ".join(errors)[:500])

