import unittest

from app.trade_tracker import evaluate_trade_candle


class TradeTrackerTests(unittest.TestCase):
    def candle(self, low, high):
        return {"low": low, "high": high}

    def test_buy_hits_tp1_without_moving_stop(self):
        result = evaluate_trade_candle(
            "BUY", 100, 98, 102, 104, 106, False, False, self.candle(99, 102.2)
        )
        self.assertEqual(result, ("TP1_HIT", True, False, ["TP1"], None))

    def test_buy_stop_before_tp1_is_stop_loss(self):
        result = evaluate_trade_candle(
            "BUY", 100, 98, 102, 104, 106, False, False, self.candle(97.9, 102.1)
        )
        self.assertEqual(result, ("STOP_LOSS", False, False, ["STOP_LOSS"], 98))

    def test_buy_after_tp1_does_not_auto_close_at_entry(self):
        result = evaluate_trade_candle(
            "BUY", 100, 98, 102, 104, 106, True, False, self.candle(99.9, 103)
        )
        self.assertEqual(result, ("TP1_HIT", True, False, [], None))

    def test_sell_hits_tp1_and_tp2(self):
        result = evaluate_trade_candle(
            "SELL", 100, 102, 98, 96, 94, False, False, self.candle(95.9, 101)
        )
        self.assertEqual(result, ("TP2_HIT", True, True, ["TP1", "TP2"], 96))

    def test_sell_after_tp2_can_reach_tp3(self):
        result = evaluate_trade_candle(
            "SELL", 100, 102, 98, 96, 94, True, True, self.candle(93.9, 99.9)
        )
        self.assertEqual(result, ("TP3_HIT", True, True, ["TP3"], 94))


if __name__ == "__main__":
    unittest.main()
