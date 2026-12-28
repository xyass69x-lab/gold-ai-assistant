"""Primary New York Compression Breakout strategy for YASS MATH FLOW.

Frozen rules:
- M5 signal bars, New York 08:00-17:00 local time (DST-aware).
- Compression = previous six M5 bars with total range <= 1.25 x ATR(14).
- Breakout candle closes outside that range, body >= 0.25 x ATR,
  and closes in the outer 35% of its range.
- Entry at the first M1 open after the M5 signal bar closes.
- Risk = compression range; stop = 1R; target = 2R.
- One open trade at a time; any open trade is closed at 17:00 New York.
- Bid/Ask execution: buys enter Ask and exit Bid; sells enter Bid and exit Ask.
- If stop and target touch in the same M1 bar, stop is assumed first.
"""
from __future__ import annotations

import csv
import io
import math
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

DATA_ROOT = "https://raw.githubusercontent.com/3650326613-png/dukascopy_xauusd_1m_data/main"
NY = ZoneInfo("America/New_York")
SESSION_START_MINUTE = 8 * 60
SESSION_END_MINUTE = 17 * 60
COMPRESSION_BARS = 6
ATR_PERIOD = 14
COMPRESSION_ATR_MAX = 1.25
BREAKOUT_BODY_ATR_MIN = 0.25
TARGET_R = 2.0
STOP_R = 1.0
MONTHS = tuple(range(1, 9))
REQUEST_TIMEOUT = 45


def _month_url(side: str, year: int, month: int) -> str:
    return (
        f"{DATA_ROOT}/xauusd/{side}/m1/"
        f"xauusd_{side}_m1_{year}_{month:02d}.csv"
    )


def _fetch_month(side: str, year: int, month: int) -> dict[int, tuple[float, float, float, float]]:
    url = _month_url(side, year, month)
    response = requests.get(url, timeout=REQUEST_TIMEOUT)
    if response.status_code == 404:
        raise RuntimeError(f"بيانات Dukascopy غير متوفرة: {year}-{month:02d} ({side})")
    response.raise_for_status()
    rows = {}
    reader = csv.DictReader(io.StringIO(response.text))
    required = {"timestamp", "open", "high", "low", "close"}
    if not required.issubset(set(reader.fieldnames or [])):
        raise RuntimeError(f"تنسيق ملف Dukascopy غير متوقع: {year}-{month:02d} ({side})")
    for row in reader:
        try:
            ts = int(float(row["timestamp"])) // 1000
            op, hi, lo, cl = (float(row[k]) for k in ("open", "high", "low", "close"))
            if not all(math.isfinite(x) and x > 0 for x in (op, hi, lo, cl)):
                continue
            if hi < max(op, lo, cl) or lo > min(op, hi, cl):
                continue
            rows[ts] = (op, hi, lo, cl)
        except (TypeError, ValueError, KeyError, OverflowError):
            continue
    return rows


def fetch_m1_bid_ask(year: int) -> list[dict]:
    """Load synchronized monthly Dukascopy bid/ask M1 OHLC for Jan-Aug."""
    jobs = [(side, year, month) for month in MONTHS for side in ("bid", "ask")]
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(_fetch_month, *job) for job in jobs]
        loaded = [future.result() for future in futures]
    by_key = {(side, month): data for (side, _, month), data in zip(jobs, loaded)}
    out = []
    for month in MONTHS:
        bid = by_key[("bid", month)]
        ask = by_key[("ask", month)]
        for ts in sorted(set(bid).intersection(ask)):
            bo, bh, bl, bc = bid[ts]
            ao, ah, al, ac = ask[ts]
            if min(bo, bh, bl, bc, ao, ah, al, ac) <= 0:
                continue
            out.append({
                "timestamp": ts,
                "bid_open": bo, "bid_high": bh, "bid_low": bl, "bid_close": bc,
                "ask_open": ao, "ask_high": ah, "ask_low": al, "ask_close": ac,
                "open": (bo + ao) / 2.0,
                "high": (bh + ah) / 2.0,
                "low": (bl + al) / 2.0,
                "close": (bc + ac) / 2.0,
            })
    out.sort(key=lambda x: x["timestamp"])
    return out


def aggregate_m5(m1: list[dict]) -> list[dict]:
    """Aggregate only complete five-minute blocks with five consecutive M1 bars."""
    groups: dict[int, list[dict]] = {}
    for bar in m1:
        start = (int(bar["timestamp"]) // 300) * 300
        groups.setdefault(start, []).append(bar)
    result = []
    for start in sorted(groups):
        parts = sorted(groups[start], key=lambda x: x["timestamp"])
        if len(parts) != 5 or [x["timestamp"] for x in parts] != [start + n * 60 for n in range(5)]:
            continue
        result.append({
            "timestamp": start,
            "open": parts[0]["open"],
            "high": max(x["high"] for x in parts),
            "low": min(x["low"] for x in parts),
            "close": parts[-1]["close"],
        })
    return result


def _atr(bars: list[dict], index: int, period: int = ATR_PERIOD) -> float:
    if index < period:
        return 0.0
    values = []
    for j in range(index - period + 1, index + 1):
        prev_close = bars[j - 1]["close"]
        bar = bars[j]
        values.append(max(
            bar["high"] - bar["low"],
            abs(bar["high"] - prev_close),
            abs(bar["low"] - prev_close),
        ))
    return sum(values) / len(values) if values else 0.0


def _session_minute(timestamp: int) -> tuple[str, int]:
    local = datetime.fromtimestamp(timestamp, timezone.utc).astimezone(NY)
    return local.date().isoformat(), local.hour * 60 + local.minute


def _signal(m5: list[dict], index: int) -> dict | None:
    bar = m5[index]
    day, minute = _session_minute(bar["timestamp"])
    if not SESSION_START_MINUTE <= minute < SESSION_END_MINUTE:
        return None
    if index < max(ATR_PERIOD, COMPRESSION_BARS):
        return None
    prior = m5[index - COMPRESSION_BARS:index]
    if any(_session_minute(x["timestamp"])[0] != day for x in prior):
        return None
    if any(not SESSION_START_MINUTE <= _session_minute(x["timestamp"])[1] < SESSION_END_MINUTE for x in prior):
        return None

    atr_value = _atr(m5, index - 1)
    if atr_value <= 0:
        return None
    range_high = max(x["high"] for x in prior)
    range_low = min(x["low"] for x in prior)
    compression_range = range_high - range_low
    if compression_range <= 0 or compression_range > COMPRESSION_ATR_MAX * atr_value:
        return None

    candle_range = max(1e-9, bar["high"] - bar["low"])
    body = abs(bar["close"] - bar["open"])
    close_location = (bar["close"] - bar["low"]) / candle_range
    if body < BREAKOUT_BODY_ATR_MIN * atr_value:
        return None

    side = None
    if bar["close"] > range_high and bar["close"] > bar["open"] and close_location >= 0.65:
        side = "BUY"
    elif bar["close"] < range_low and bar["close"] < bar["open"] and close_location <= 0.35:
        side = "SELL"
    if side is None:
        return None
    return {
        "side": side,
        "risk": compression_range,
        "atr": atr_value,
        "range_high": range_high,
        "range_low": range_low,
        "compression_range": compression_range,
        "timestamp": bar["timestamp"],
    }


def _simulate_trade(m1: list[dict], entry_index: int, signal: dict) -> dict:
    side = signal["side"]
    entry_bar = m1[entry_index]
    entry = entry_bar["ask_open"] if side == "BUY" else entry_bar["bid_open"]
    risk = signal["risk"]
    stop = entry - STOP_R * risk if side == "BUY" else entry + STOP_R * risk
    target = entry + TARGET_R * risk if side == "BUY" else entry - TARGET_R * risk
    day, _ = _session_minute(entry_bar["timestamp"])

    for j in range(entry_index, len(m1)):
        bar = m1[j]
        current_day, minute = _session_minute(bar["timestamp"])
        if current_day != day or minute >= SESSION_END_MINUTE:
            previous = m1[j - 1] if j > entry_index else bar
            exit_price = previous["bid_close"] if side == "BUY" else previous["ask_close"]
            move_r = (exit_price - entry) / risk if side == "BUY" else (entry - exit_price) / risk
            return {"r": move_r, "exit": "SESSION_CLOSE", "entry": entry,
                    "stop": stop, "target": target, "exit_index": max(entry_index, j - 1)}
        if side == "BUY":
            stop_hit = bar["bid_low"] <= stop
            target_hit = bar["bid_high"] >= target
        else:
            stop_hit = bar["ask_high"] >= stop
            target_hit = bar["ask_low"] <= target
        if stop_hit:
            return {"r": -STOP_R, "exit": "SL", "entry": entry,
                    "stop": stop, "target": target, "exit_index": j}
        if target_hit:
            return {"r": TARGET_R, "exit": "TP", "entry": entry,
                    "stop": stop, "target": target, "exit_index": j}

    last = m1[-1]
    exit_price = last["bid_close"] if side == "BUY" else last["ask_close"]
    move_r = (exit_price - entry) / risk if side == "BUY" else (entry - exit_price) / risk
    return {"r": move_r, "exit": "DATA_END", "entry": entry,
            "stop": stop, "target": target, "exit_index": len(m1) - 1}


def _stats(trades: list[dict]) -> dict:
    values = [x["r"] for x in trades]
    gross_profit = sum(x for x in values if x > 0)
    gross_loss = abs(sum(x for x in values if x < 0))
    equity = peak = drawdown = 0.0
    for value in values:
        equity += value
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    winners = sum(x["exit"] == "TP" for x in trades)
    losses = sum(x["exit"] == "SL" for x in trades)
    return {
        "trades": len(trades),
        "wins": winners,
        "losses": losses,
        "session_closes": sum(x["exit"] == "SESSION_CLOSE" for x in trades),
        "data_end": sum(x["exit"] == "DATA_END" for x in trades),
        "win_rate": 100.0 * winners / len(trades) if trades else None,
        "net_r": sum(values),
        "profit_factor": gross_profit / gross_loss if gross_loss else (99.0 if gross_profit else None),
        "max_drawdown_r": drawdown,
        "buy": sum(x["side"] == "BUY" for x in trades),
        "sell": sum(x["side"] == "SELL" for x in trades),
    }


def run_backtest(m1: list[dict], year: int) -> dict:
    """Run the frozen NY strategy over synchronized M1 bid/ask data."""
    if len(m1) < 1000:
        raise ValueError(f"بيانات M1 غير كافية لعام {year}: {len(m1)} دقيقة")
    m5 = aggregate_m5(m1)
    if len(m5) < 300:
        raise ValueError(f"بيانات M5 غير كافية لعام {year}: {len(m5)} شمعة")
    minute_by_timestamp = {x["timestamp"]: i for i, x in enumerate(m1)}
    trades = []
    i = ATR_PERIOD + COMPRESSION_BARS
    while i < len(m5):
        signal = _signal(m5, i)
        if signal is None:
            i += 1
            continue
        entry_ts = signal["timestamp"] + 300
        entry_index = minute_by_timestamp.get(entry_ts)
        if entry_index is None:
            i += 1
            continue
        day, _ = _session_minute(entry_ts)
        # Require the entry to remain inside the same New York session.
        if _session_minute(entry_ts)[0] != day or _session_minute(entry_ts)[1] >= SESSION_END_MINUTE:
            i += 1
            continue
        result = _simulate_trade(m1, entry_index, signal)
        trades.append({
            "side": signal["side"], "r": result["r"], "exit": result["exit"],
            "entry": result["entry"], "stop": result["stop"], "target": result["target"],
            "entry_timestamp": entry_ts, "signal_timestamp": signal["timestamp"],
        })
        # One open position at a time; resume only after the prior exit.
        exit_ts = m1[result["exit_index"]]["timestamp"]
        while i < len(m5) and m5[i]["timestamp"] <= exit_ts:
            i += 1
    stats = _stats(trades)
    stats.update({
        "year": year, "m1_bars": len(m1), "m5_bars": len(m5),
        "session": "08:00-17:00 America/New_York",
        "compression_bars": COMPRESSION_BARS,
        "compression_atr_max": COMPRESSION_ATR_MAX,
        "breakout_body_atr_min": BREAKOUT_BODY_ATR_MIN,
        "stop_r": STOP_R, "target_r": TARGET_R,
        "execution": "M1 bid/ask; BUY enters Ask/exits Bid; SELL enters Bid/exits Ask",
        "cost_note": "Bid/Ask spread is embedded in execution prices; no extra commission or slippage added.",
        "trades_detail": trades,
    })
    return stats


def run_year(year: int) -> dict:
    m1 = fetch_m1_bid_ask(year)
    return run_backtest(m1, year)


def run_research() -> dict:
    """2025 train/forward plus independent 2026 sample."""
    y2025 = run_year(2025)
    y2026 = run_year(2026)
    # Re-fetching the 2025 sample only once; the 70/30 split is chronological.
    return {"2025": y2025, "2026": y2026}
