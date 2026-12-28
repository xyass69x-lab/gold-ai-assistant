"""M15-only YASS MATH FLOW research backtest with Dukascopy candle volume.
Signed candle-volume is a directional volume proxy, not aggressor delta/CVD.
"""
from __future__ import annotations

import csv
import datetime as dt
import subprocess
import tempfile
from pathlib import Path

MIN_BARS = 220
LOOKBACK = 20
RELATIVE_VOLUME_MIN = 1.0
COST_R = 0.06
HORIZON = 36


def fetch_m15_bars(days: int = 100) -> list[dict]:
    """Fetch synchronized XAUUSD M15 OHLC + volume from Dukascopy."""
    if not 60 <= days <= 120:
        raise ValueError("نطاق بيانات M15 يجب أن يكون بين 60 و120 يوماً")
    end = dt.datetime.now(dt.timezone.utc).date()
    start = end - dt.timedelta(days=days)
    with tempfile.TemporaryDirectory(prefix="yass_m15_") as tmp:
        cmd = [
            "dukascopy-node", "-i", "xauusd", "-from", start.isoformat(),
            "-to", end.isoformat(), "-t", "m15", "-f", "csv", "-v",
            "-vu", "units", "--directory", tmp, "--file-name", "xauusd_m15",
            "--batch-size", "3", "--batch-pause", "1200", "--retries", "3",
        ]
        try:
            run = subprocess.run(cmd, capture_output=True, text=True,
                                 timeout=240, check=False)
        except FileNotFoundError as exc:
            raise RuntimeError("أداة Dukascopy غير مثبتة في بيئة التشغيل") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("انتهت مهلة تنزيل شموع M15 من Dukascopy") from exc
        if run.returncode != 0:
            detail = (run.stderr or run.stdout or "فشل التنزيل")[-500:]
            raise RuntimeError("Dukascopy M15: " + detail)
        files = sorted(Path(tmp).glob("*.csv"))
        if not files:
            raise RuntimeError("Dukascopy لم يرجع ملف M15 CSV")
        out = []
        for path in files:
            with path.open(newline="", encoding="utf-8") as fh:
                for row in csv.DictReader(fh):
                    try:
                        ts = int(float(row["timestamp"])) // 1000
                        o, h, l, c, v = [float(row[k]) for k in
                            ("open", "high", "low", "close", "volume")]
                        if min(o, h, l, c) <= 0 or v <= 0 or h < max(o, l, c) or l > min(o, h, c):
                            continue
                        # Dukascopy timestamps mark candle open; exclude a still-forming candle.
                        if ts + 900 > int(dt.datetime.now(dt.timezone.utc).timestamp()):
                            continue
                        out.append({"timestamp": ts, "open": o, "high": h,
                                    "low": l, "close": c, "volume": v})
                    except (KeyError, TypeError, ValueError):
                        continue
        bars = sorted({b["timestamp"]: b for b in out}.values(),
                      key=lambda x: x["timestamp"])
        if len(bars) < MIN_BARS + 2:
            raise RuntimeError(f"بيانات M15 غير كافية: {len(bars)} شمعة بحجم صالح")
        return bars


def _atr(bars: list[dict], i: int, period: int = 14) -> float:
    values = []
    for j in range(max(1, i - period + 1), i + 1):
        prev = bars[j - 1]["close"]
        b = bars[j]
        values.append(max(b["high"] - b["low"],
                          abs(b["high"] - prev), abs(b["low"] - prev)))
    return sum(values) / len(values) if values else 0.0


def _simulate(bars, entry_i, side, entry, risk):
    stop = entry - risk if side == "BUY" else entry + risk
    tp1 = entry + (1.5 * risk if side == "BUY" else -1.5 * risk)
    tp2 = entry + (2.5 * risk if side == "BUY" else -2.5 * risk)
    partial = False
    end = min(len(bars) - 1, entry_i + HORIZON)
    for j in range(entry_i, end + 1):
        b = bars[j]
        stopped = (b["low"] <= (entry if partial else stop)) if side == "BUY" else (b["high"] >= (entry if partial else stop))
        hit1 = b["high"] >= tp1 if side == "BUY" else b["low"] <= tp1
        hit2 = b["high"] >= tp2 if side == "BUY" else b["low"] <= tp2
        if stopped:
            return ((0.75 if partial else -1.0) - COST_R, j, "BE" if partial else "SL", partial)
        if hit2:
            return 2.0 - COST_R, j, "TP2", True
        if hit1:
            partial = True
    last = bars[end]
    move = (last["close"] - entry) / risk if side == "BUY" else (entry - last["close"]) / risk
    return ((0.75 + 0.5 * move) if partial else move) - COST_R, end, "TIME", partial


def _stats(rows):
    rs = [r["r"] for r in rows]
    gross_profit = sum(x for x in rs if x > 0)
    gross_loss = abs(sum(x for x in rs if x < 0))
    equity = peak = drawdown = 0.0
    for value in rs:
        equity += value
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    wins = sum(x > 0 for x in rs)
    losses = sum(x < 0 for x in rs)
    return {
        "trades": len(rows), "wins": wins, "losses": losses,
        "win_rate": wins / len(rows) * 100 if rows else None,
        "buy": sum(r["side"] == "BUY" for r in rows),
        "sell": sum(r["side"] == "SELL" for r in rows),
        "tp1": sum(r["tp1"] for r in rows),
        "tp2": sum(r["exit"] == "TP2" for r in rows),
        "sl": sum(r["exit"] == "SL" for r in rows),
        "be": sum(r["exit"] == "BE" for r in rows),
        "time": sum(r["exit"] == "TIME" for r in rows),
        "net_r": sum(rs), "gross_profit_r": gross_profit,
        "gross_loss_r": gross_loss,
        "pf": gross_profit / gross_loss if gross_loss else (99.0 if gross_profit else None),
        "dd": drawdown,
        "avg_win_r": gross_profit / wins if wins else 0.0,
        "avg_loss_r": gross_loss / losses if losses else 0.0,
    }


def _signal(bars, i):
    b = bars[i]
    prior = bars[i - LOOKBACK:i]
    atr = _atr(bars, i)
    if atr <= 0:
        return None
    candle_range = max(1e-9, b["high"] - b["low"])
    pressure = 2 * ((b["close"] - b["low"]) / candle_range) - 1
    prev_high = max(x["high"] for x in prior)
    prev_low = min(x["low"] for x in prior)
    sweep_low = b["low"] < prev_low and b["close"] > prev_low
    sweep_high = b["high"] > prev_high and b["close"] < prev_high
    avg_volume = sum(x["volume"] for x in prior) / len(prior)
    relative_volume = b["volume"] / avg_volume if avg_volume > 0 else 0.0
    # Directional candle-volume proxy; it is not aggressor-side executed delta.
    signed_delta = ((b["close"] - b["open"]) / candle_range) * relative_volume
    side = None
    if (sweep_low and pressure >= 0.25 and b["close"] > b["open"]
            and signed_delta >= RELATIVE_VOLUME_MIN):
        side = "BUY"
    elif (sweep_high and pressure <= -0.25 and b["close"] < b["open"]
            and signed_delta <= -RELATIVE_VOLUME_MIN):
        side = "SELL"
    if not side:
        return None
    entry = bars[i + 1]["open"]
    swing = min(x["low"] for x in bars[i - 5:i + 1]) if side == "BUY" else max(x["high"] for x in bars[i - 5:i + 1])
    risk = max(1.2 * atr, entry - swing + 0.1 * atr if side == "BUY" else swing - entry + 0.1 * atr)
    if risk > 3 * atr:
        return None
    return {"side": side, "entry": entry, "risk": risk,
            "relative_volume": relative_volume, "signed_delta": signed_delta}


def _walk(bars, start, stop):
    rows = []
    i = max(MIN_BARS, start)
    stop = min(stop, len(bars) - 1)
    while i < stop:
        signal = _signal(bars, i)
        if not signal:
            i += 1
            continue
        entry_i = i + 1
        net, exit_i, outcome, tp1 = _simulate(
            bars, entry_i, signal["side"], signal["entry"], signal["risk"])
        rows.append({"r": net, "side": signal["side"], "exit": outcome,
                     "tp1": tp1, "relative_volume": signal["relative_volume"],
                     "signed_delta": signal["signed_delta"]})
        i = exit_i + 1
    return rows


def run():
    bars = fetch_m15_bars()
    split = int(len(bars) * 0.7)
    full_rows = _walk(bars, MIN_BARS, len(bars) - 1)
    oos_rows = _walk(bars, split, len(bars) - 1)
    return {
        "interval": "M15", "bars": len(bars),
        "first": bars[0]["timestamp"], "last": bars[-1]["timestamp"],
        "volume_bars": len(bars), "full": _stats(full_rows),
        "oos": _stats(oos_rows),
        "full_buy": _stats([r for r in full_rows if r["side"] == "BUY"]),
        "full_sell": _stats([r for r in full_rows if r["side"] == "SELL"]),
        "oos_buy": _stats([r for r in oos_rows if r["side"] == "BUY"]),
        "oos_sell": _stats([r for r in oos_rows if r["side"] == "SELL"]),
        "delta_filter": f"signed candle body / range × relative Dukascopy candle volume; require |score| >= {RELATIVE_VOLUME_MIN:.2f}",
        "method": "Dukascopy XAUUSD M15 OHLC + candle volume; signed candle-volume proxy (not aggressor delta/CVD); pressure=close location; sweep of prior 20-bar high/low; next-open entry; SL prioritized on same-bar collision; TP1=1.5R/TP2=2.5R; 0.06R cost; no overlapping trades."
    }
