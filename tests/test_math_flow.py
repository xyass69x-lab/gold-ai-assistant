import os
import unittest

# The production default is a Render-mounted path; CI uses a writable temp path.
os.environ.setdefault("YASS_MATH_FLOW_DATABASE_PATH", "/tmp/yass_math_flow_tests.sqlite3")

from app.math_flow import _simulate_math_flow_trade


class MathFlowTradeSimulationTests(unittest.TestCase):
    def bar(self, low, high, close=100.0):
        return {"low": low, "high": high, "close": close}

    def test_buy_stop_before_tp1_is_full_loss(self):
        result = _simulate_math_flow_trade(
            [self.bar(98.9, 101.3)], 0, "BUY", 100.0, 1.25, 1.0, 10
        )
        self.assertEqual(result["r"], -1.0)
        self.assertEqual(result["outcome"], "LOSS")
        self.assertFalse(result["tp1_hit"])

    def test_buy_tp2_closes_both_halves_for_1_8r(self):
        result = _simulate_math_flow_trade(
            [self.bar(99.5, 103.1)], 0, "BUY", 100.0, 1.25, 1.0, 10
        )
        self.assertAlmostEqual(result["r"], 1.8)
        self.assertEqual(result["outcome"], "WIN")
        self.assertTrue(result["tp1_hit"])

    def test_buy_tp1_then_break_even_locks_0_6r(self):
        result = _simulate_math_flow_trade(
            [self.bar(100.0, 101.6), self.bar(99.9, 100.5)],
            0, "BUY", 100.0, 1.25, 1.0, 10
        )
        self.assertAlmostEqual(result["r"], 0.6)
        self.assertEqual(result["outcome"], "WIN")

    def test_sell_tp2_closes_both_halves_for_1_8r(self):
        result = _simulate_math_flow_trade(
            [self.bar(96.9, 100.5)], 0, "SELL", 100.0, 1.25, 1.0, 10
        )
        self.assertAlmostEqual(result["r"], 1.8)
        self.assertEqual(result["outcome"], "WIN")

    def test_sell_tp1_then_break_even_locks_0_6r(self):
        result = _simulate_math_flow_trade(
            [self.bar(98.4, 100.0), self.bar(99.5, 100.1)],
            0, "SELL", 100.0, 1.25, 1.0, 10
        )
        self.assertAlmostEqual(result["r"], 0.6)
        self.assertEqual(result["outcome"], "WIN")

    def test_stop_wins_if_stop_and_tp1_touch_same_candle(self):
        result = _simulate_math_flow_trade(
            [self.bar(98.7, 101.6)], 0, "BUY", 100.0, 1.25, 1.0, 10
        )
        self.assertEqual(result["r"], -1.0)
        self.assertFalse(result["tp1_hit"])

    def test_invalid_risk_is_rejected(self):
        with self.assertRaises(ValueError):
            _simulate_math_flow_trade(
                [self.bar(99.0, 101.0)], 0, "BUY", 100.0, 0.0, 1.0, 10
            )


if __name__ == "__main__":
    unittest.main()
