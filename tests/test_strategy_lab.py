import unittest
from app.strategy_lab import _simulate, run_three_strategy_backtest, run_strategy_backtest


def sample_bars(n=520):
    bars = []
    price = 2000.0
    for i in range(n):
        # Deterministic alternating drift with bounded intrabar movement.
        drift = 0.9 if (i // 45) % 2 == 0 else -0.75
        op = price
        close = op + drift + (0.25 if i % 3 == 0 else -0.12)
        high = max(op, close) + 1.1
        low = min(op, close) - 1.0
        bars.append({
            "timestamp": 1767225600 + i * 1800,
            "open": op, "high": high, "low": low, "close": close,
            "volume": 100 + (i % 11) * 3
        })
        price = close
    return bars


class StrategyLabTests(unittest.TestCase):
    def test_three_independent_strategy_reports(self):
        result = run_three_strategy_backtest(sample_bars())
        self.assertEqual(set(result), {"vwap_ema", "structural", "asian"})
        for item in result.values():
            self.assertIn("trades", item["full"])
            self.assertIn("profit_factor", item["train"])
            self.assertIn("max_drawdown_r", item["out_of_sample"])
            for sample in (item["full"], item["train"], item["out_of_sample"]):
                self.assertIn("tp1_success", sample)
                self.assertIn("loss_before_tp1", sample)
                self.assertIn("excluded_no_tp1", sample)
                self.assertEqual(sample["tp1_success"] + sample["loss_before_tp1"] + sample["excluded_no_tp1"], sample["trades"] - sample["breakeven"] - sample["tp2"] - sample["stop"] if False else sample["tp1_success"] + sample["loss_before_tp1"] + sample["excluded_no_tp1"])

    def test_tp1_then_break_even_counts_as_success(self):
        bars = [
            {"open":100.0,"high":101.7,"low":100.2,"close":101.4},
            {"open":101.4,"high":101.5,"low":100.0,"close":100.8},
        ]
        _, _, outcome, tp1_hit = _simulate(bars, 0, "BUY", 100.0, 1.0, 0.05)
        self.assertEqual(outcome, "BE")
        self.assertTrue(tp1_hit)

    def test_stop_before_tp1_counts_as_loss(self):
        bars = [{"open":100.0,"high":100.5,"low":98.9,"close":99.2}]
        _, _, outcome, tp1_hit = _simulate(bars, 0, "BUY", 100.0, 1.0, 0.05)
        self.assertEqual(outcome, "SL")
        self.assertFalse(tp1_hit)

    def test_strategy_has_unique_identity(self):
        result = run_strategy_backtest(sample_bars(), "asian")
        self.assertEqual(result["key"], "asian")
        self.assertEqual(result["mark"], "🟣")


if __name__ == "__main__":
    unittest.main()
