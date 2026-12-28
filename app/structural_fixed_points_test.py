"""Fixed-dollar-points research variant for Structural Breakout Retest.

Research only. Does not modify the baseline strategy or live signal engine.
Uses the original structural signal generator, next-candle-open entry, fixed
$12 stop and three equal partial exits at +$10, +$15 and +$25.
The stop never moves. OHLC ambiguity is resolved conservatively: if a candle
touches the stop and any target, the stop is assumed to occur first.
"""
from datetime import datetime, timezone

from app.strategy_lab import MIN_BARS, _signals

STOP_USD = 12.0
TARGETS_USD = (10.0, 15.0, 25.0)
PARTIAL_FRACTION = 1.0 / 3.0


def _simulate_fixed(bars, entry_i, side, entry, max_hold=24):
    stop = entry - STOP_USD if side == "BUY" else entry + STOP_USD
    targets = [
        entry + x if side == "BUY" else entry - x
        for x in TARGETS_USD
    ]
    hit = [False, False, False]
    last = min(len(bars) - 1, entry_i + max_hold)
    exit_i = last
    exit_price = bars[last]["close"]
    outcome = "TIME"

    for j in range(entry_i, last + 1):
        candle = bars[j]
        stop_hit = (
            candle["low"] <= stop if side == "BUY"
            else candle["high"] >= stop
        )
        if stop_hit:
            # Conservative intrabar ordering: fixed stop precedes targets.
            exit_i, exit_price, outcome = j, stop, "SL"
            break

        for k, target in enumerate(targets):
            if hit[k]:
                continue
            target_hit = (
                candle["high"] >= target if side == "BUY"
                else candle["low"] <= target
            )
            if target_hit:
                hit[k] = True

        if all(hit):
            exit_i, exit_price, outcome = j, targets[-1], "TP3"
            break

    # Equal thirds: realized P/L is the sum of each closed third.
    pnl = 0.0
    for k, was_hit in enumerate(hit):
        if was_hit:
            pnl += TARGETS_USD[k] * PARTIAL_FRACTION

    remaining = sum(1 for was_hit in hit if not was_hit)
    if remaining:
        final_price = stop if outcome == "SL" else exit_price
        move = final_price - entry if side == "BUY" else entry - final_price
        pnl += move * PARTIAL_FRACTION * remaining

    if outcome == "SL" and not any(hit):
        label = "SL"
    elif outcome == "SL":
        label = "PARTIAL+SL"
    elif all(hit):
        label = "TP3"
    elif any(hit):
        label = "PARTIAL+TIME"
    else:
        label = "TIME"

    return {
        "pnl_usd": pnl,
        "exit_i": exit_i,
        "exit": label,
        "hit": hit,
        "stop": stop,
        "targets": targets,
        "exit_price": exit_price,
    }


def _run_sample(bars, start_index=MIN_BARS):
    signals = _signals(bars, "structural")
    rows = []
    i = max(MIN_BARS, start_index)
    while i < len(bars) - 1:
        signal = signals[i]
        if not signal:
            i += 1
            continue
        entry_i = i + 1
        entry = bars[entry_i]["open"]
        result = _simulate_fixed(bars, entry_i, signal["side"], entry)
        entry_time = datetime.fromtimestamp(
            bars[entry_i]["timestamp"], timezone.utc
        ).strftime("%Y-%m-%d %H:%M UTC")
        exit_time = datetime.fromtimestamp(
            bars[result["exit_i"]]["timestamp"], timezone.utc
        ).strftime("%Y-%m-%d %H:%M UTC")
        rows.append({
            "side": signal["side"],
            "entry": entry,
            "entry_time": entry_time,
            "exit_time": exit_time,
            **result,
        })
        i = result["exit_i"] + 1
    return rows


def _stats(rows):
    pnls = [row["pnl_usd"] for row in rows]
    wins = sum(value > 0 for value in pnls)
    gross_profit = sum(value for value in pnls if value > 0)
    gross_loss = abs(sum(value for value in pnls if value < 0))
    equity = peak = drawdown = 0.0
    for value in pnls:
        equity += value
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    return {
        "trades": len(rows),
        "positive_trades": wins,
        "negative_trades": sum(value < 0 for value in pnls),
        "tp1_hit": sum(row["hit"][0] for row in rows),
        "tp2_hit": sum(row["hit"][1] for row in rows),
        "tp3_hit": sum(row["hit"][2] for row in rows),
        "net_usd": sum(pnls),
        "net_r": sum(pnls) / STOP_USD,
        "profit_factor": (
            gross_profit / gross_loss if gross_loss
            else (99.0 if gross_profit else None)
        ),
        "max_drawdown_usd": drawdown,
        "buy": sum(row["side"] == "BUY" for row in rows),
        "sell": sum(row["side"] == "SELL" for row in rows),
    }


def run_structural_fixed_points_test(bars):
    """Run full, train and chronological OOS tests on supplied closed M30 bars."""
    if len(bars) < MIN_BARS + 20:
        raise ValueError(
            f"بيانات M30 غير كافية: {len(bars)} شمعة؛ نحتاج {MIN_BARS + 20} على الأقل"
        )
    split = int(len(bars) * 0.70)
    warm_start = max(0, split - MIN_BARS)

    full_rows = _run_sample(bars)
    train_rows = _run_sample(bars[:split])
    oos_rows = _run_sample(
        bars[warm_start:],
        start_index=split - warm_start,
    )
    return {
        "bars": len(bars),
        "train_bars": split,
        "oos_bars": len(bars) - split,
        "full": _stats(full_rows),
        "train": _stats(train_rows),
        "oos": _stats(oos_rows),
        "oos_trades": oos_rows,
        "assumptions": {
            "stop_usd": STOP_USD,
            "targets_usd": list(TARGETS_USD),
            "partial_fraction": PARTIAL_FRACTION,
            "stop_moves": False,
            "entry": "next M30 candle open",
            "max_hold_bars": 24,
            "intrabar": "stop-first conservative OHLC",
            "costs": "spread/slippage/commission not included",
        },
    }
