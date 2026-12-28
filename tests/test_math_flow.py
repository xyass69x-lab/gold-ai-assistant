import os
import unittest

os.environ.setdefault("YASS_MATH_FLOW_DATABASE_PATH", "/tmp/yass_math_flow_tests.sqlite3")

from app.amd_ifvg_strategy import analyze, run_backtest


class AMDIFVGTests(unittest.TestCase):
    def flat_bars(self, count=100):
        bars = []
        for i in range(count):
            price = 2000.0
            bars.append({
                "timestamp": 1800000000 + i * 1800,
                "open": price,
                "high": price + 0.4,
                "low": price - 0.4,
                "close": price + (0.05 if i % 2 else -0.05),
            })
        return bars

    def test_no_signal_without_four_stage_sequence(self):
        self.assertIsNone(analyze(self.flat_bars()))

    def test_backtest_returns_separate_train_and_oos_metrics(self):
        result = run_backtest(self.flat_bars())
        self.assertIn("train", result)
        self.assertIn("out_of_sample", result)
        self.assertEqual(result["strategy"], "AMD + IFVG only")
        self.assertEqual(result["full"]["trades"], 0)
        self.assertEqual(result["cost_r"], 0.05)

    def test_backtest_reports_buy_and_sell_separately(self):
        result = run_backtest(self.flat_bars())
        self.assertIn("BUY", result["by_side"])
        self.assertIn("SELL", result["by_side"])

    def test_incomplete_history_does_not_signal(self):
        self.assertIsNone(analyze(self.flat_bars(20)))


if __name__ == "__main__":
    unittest.main()
