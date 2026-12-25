"""Advisory-only trade milestones. No automatic execution or stop movement."""


def evaluate_trade_candle(
    side, entry, stop_loss, take_profit_1, take_profit_2, take_profit_3,
    tp1_hit, tp2_hit, candle
):
    """Return (new_state, tp1_hit, tp2_hit, events, exit_price).

    The original stop remains the invalidation level. TP1 does not move the
    stop to breakeven; after TP1 the bot only sends advisory alerts.
    """
    side = str(side).upper()
    if side not in ("BUY", "SELL"):
        raise ValueError("side must be BUY or SELL")

    if side == "BUY":
        stop_touched = candle["low"] <= stop_loss
        tp1_touched = candle["high"] >= take_profit_1
        tp2_touched = candle["high"] >= take_profit_2
        tp3_touched = candle["high"] >= take_profit_3
    else:
        stop_touched = candle["high"] >= stop_loss
        tp1_touched = candle["low"] <= take_profit_1
        tp2_touched = candle["low"] <= take_profit_2
        tp3_touched = candle["low"] <= take_profit_3

    if stop_touched:
        status = "STOP_AFTER_TP1" if tp1_hit else "STOP_LOSS"
        return status, bool(tp1_hit), bool(tp2_hit), [status], stop_loss

    events = []
    new_tp1 = bool(tp1_hit)
    new_tp2 = bool(tp2_hit)
    if tp3_touched:
        if not tp1_hit:
            events.append("TP1")
        if not tp2_hit:
            events.append("TP2")
        events.append("TP3")
        return "TP3_HIT", True, True, events, take_profit_3
    if tp2_touched and not tp2_hit:
        if not tp1_hit:
            events.append("TP1")
        events.append("TP2")
        return "TP2_HIT", True, True, events, take_profit_2
    if tp1_touched and not tp1_hit:
        return "TP1_HIT", True, False, ["TP1"], None

    if tp2_hit:
        return "TP2_HIT", new_tp1, new_tp2, [], None
    if tp1_hit:
        return "TP1_HIT", new_tp1, new_tp2, [], None
    return "OPEN", new_tp1, new_tp2, [], None
