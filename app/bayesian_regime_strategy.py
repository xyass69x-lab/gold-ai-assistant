"""Research-only Bayesian regime-switching strategy for XAU/USD M30.

No live signal integration. Uses a causal three-state Gaussian HMM filter with
fixed, documented emissions and a persistent transition matrix. Parameters are
hypotheses, not fitted to the backtest sample.
"""
from __future__ import annotations

import math


STATES = ("BEAR", "RANGE", "BULL")
MEANS = ((-0.80, -0.16), (0.0, 0.0), (0.80, 0.16))
STDS = ((1.15, 0.24), (0.65, 0.16), (1.15, 0.24))
TRANSITION = (
    (0.970, 0.020, 0.010),
    (0.015, 0.970, 0.015),
    (0.010, 0.020, 0.970),
)
INITIAL = (1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0)
MIN_BARS = 220
POSTERIOR_THRESHOLD = 0.72
ATR_PERIOD = 14
EMA_FAST = 20
EMA_SLOW = 50
STOP_ATR = 1.25
TP1_ATR = 1.5
TP2_ATR = 3.0
HORIZON = 24


def ema(values, period):
    out = [None] * len(values)
    if len(values) < period:
        return out
    alpha = 2.0 / (period + 1.0)
    current = sum(values[:period]) / period
    out[period - 1] = current
    for i in range(period, len(values)):
        current = alpha * values[i] + (1.0 - alpha) * current
        out[i] = current
    return out


def atr(bars, period=ATR_PERIOD):
    tr = []
    for i, bar in enumerate(bars):
        previous = bars[i - 1]["close"] if i else bar["close"]
        tr.append(max(bar["high"] - bar["low"],
                      abs(bar["high"] - previous),
                      abs(bar["low"] - previous)))
    out = [None] * len(bars)
    if len(tr) >= period:
        current = sum(tr[:period]) / period
        out[period - 1] = current
        for i in range(period, len(tr)):
            current = (current * (period - 1) + tr[i]) / period
            out[i] = current
    return out


def _normal_pdf(x, mean, std):
    z = (x - mean) / std
    return math.exp(-0.5 * z * z) / (std * math.sqrt(2.0 * math.pi))


def _emission_likelihood(features):
    result = []
    for state in range(3):
        likelihood = 1.0
        for k in range(2):
            likelihood *= _normal_pdf(features[k], MEANS[state][k], STDS[state][k])
        result.append(max(likelihood, 1e-300))
    return result


def bayesian_regime_probabilities(bars, index, atr_values=None, fast_ema=None):
    """Forward-only HMM filtering; only observations through index are used."""
    if index < MIN_BARS:
        return None
    closes = [b["close"] for b in bars[:index + 1]]
    atr_values = atr_values or atr(bars[:index + 1])
    fast_ema = fast_ema or ema(closes, EMA_FAST)
    posterior = list(INITIAL)
    start = max(EMA_SLOW, index - 119)
    for i in range(start, index + 1):
        if atr_values[i] is None or atr_values[i] <= 0 or fast_ema[i] is None:
            continue
        lookback = max(0, i - 8)
        normalized_return = (closes[i] - closes[lookback]) / (
            atr_values[i] * math.sqrt(max(1, i - lookback)))
        slope = (fast_ema[i] - fast_ema[max(0, i - 4)]) / atr_values[i]
        features = (normalized_return, slope)
        likelihood = _emission_likelihood(features)
        predicted = [
            sum(posterior[old] * TRANSITION[old][new] for old in range(3))
            for new in range(3)
        ]
        updated = [predicted[k] * likelihood[k] for k in range(3)]
        total = sum(updated)
        if total > 0 and math.isfinite(total):
            posterior = [x / total for x in updated]
    return dict(zip(STATES, posterior))


def _simulate(bars, entry_index, side, entry, risk, atr_value, horizon):
    stop = entry - risk if side == "BUY" else entry + risk
    tp1 = entry + TP1_ATR * atr_value if side == "BUY" else entry - TP1_ATR * atr_value
    tp2 = entry + TP2_ATR * atr_value if side == "BUY" else entry - TP2_ATR * atr_value
    tp1_hit = False
    last = min(len(bars) - 1, entry_index + horizon)
    for j in range(entry_index, last + 1):
        bar = bars[j]
        stop_hit = bar["low"] <= (entry if tp1_hit else stop) if side == "BUY" else bar["high"] >= (entry if tp1_hit else stop)
        first_hit = bar["high"] >= tp1 if side == "BUY" else bar["low"] <= tp1
        second_hit = bar["high"] >= tp2 if side == "BUY" else bar["low"] <= tp2
        if stop_hit:  # conservative ordering if stop and target are both touched
            return (-1.0 if not tp1_hit else 0.6), j, "SL" if not tp1_hit else "BE"
        if second_hit:
            return 1.8, j, "TP2"
        if first_hit:
            tp1_hit = True
    move_r = ((bars[last]["close"] - entry) / risk if side == "BUY"
              else (entry - bars[last]["close"]) / risk)
    return (0.6 + 0.5 * move_r if tp1_hit else move_r), last, "TIME"


def _stats(trades):
    values = [t["net_r"] for t in trades]
    wins = sum(1 for t in trades if t["outcome"] in ("TP2", "BE"))
    losses = sum(1 for t in trades if t["outcome"] == "SL")
    gross_profit = sum(x for x in values if x > 0)
    gross_loss = abs(sum(x for x in values if x < 0))
    equity = peak = drawdown = 0.0
    for value in values:
        equity += value
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    return {
        "trades": len(trades), "wins": wins, "losses": losses,
        "time_exits": sum(t["outcome"] == "TIME" for t in trades),
        "win_rate": 100.0 * wins / (wins + losses) if wins + losses else None,
        "net_r": sum(values),
        "profit_factor": gross_profit / gross_loss if gross_loss else (99.0 if gross_profit else None),
        "max_drawdown_r": drawdown,
    }


def run_bayesian_backtest(bars, cost_r=0.05):
    """Walk-forward research backtest. cost_r is deducted per completed trade."""
    if len(bars) <= MIN_BARS + 2:
        raise ValueError(f"Need more than {MIN_BARS + 2} closed bars")
    closes = [b["close"] for b in bars]
    fast = ema(closes, EMA_FAST)
    slow = ema(closes, EMA_SLOW)
    atr_values = atr(bars)
    trades = []
    i = MIN_BARS
    while i < len(bars) - 1:
        probs = bayesian_regime_probabilities(bars, i, atr_values, fast)
        if probs is None or atr_values[i] is None or atr_values[i] <= 0:
            i += 1
            continue
        side = None
        if (probs["BULL"] >= POSTERIOR_THRESHOLD and closes[i] > fast[i]
                and fast[i] > slow[i] and fast[i] > fast[i - 4]):
            side = "BUY"
        elif (probs["BEAR"] >= POSTERIOR_THRESHOLD and closes[i] < fast[i]
                and fast[i] < slow[i] and fast[i] < fast[i - 4]):
            side = "SELL"
        if side is None:
            i += 1
            continue
        entry = bars[i + 1]["open"]
        risk = STOP_ATR * atr_values[i]
        gross_r, exit_index, outcome = _simulate(
            bars, i + 1, side, entry, risk, atr_values[i], HORIZON
        )
        trades.append({
            "side": side, "entry_index": i + 1,
            "timestamp": bars[i + 1].get("timestamp"),
            "posterior": probs["BULL"] if side == "BUY" else probs["BEAR"],
            "gross_r": gross_r, "net_r": gross_r - cost_r,
            "outcome": outcome, "exit_index": exit_index,
        })
        i = exit_index + 1
    by_side = {
        side: _stats([t for t in trades if t["side"] == side])
        for side in ("BUY", "SELL")
    }
    return {
        "model": "Bayesian 3-state Gaussian HMM (research prototype)",
        "bars": len(bars), "posterior_threshold": POSTERIOR_THRESHOLD,
        "cost_r_per_trade": cost_r, "overall": _stats(trades),
        "by_side": by_side, "trade_details": trades,
        "warning": "Research only; no news, order-flow, bank-flow or spread history is inferred from OHLC.",
    }
