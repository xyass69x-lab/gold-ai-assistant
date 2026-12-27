import unittest
from app.strategy_lab import run_three_strategy_backtest, run_strategy_backtest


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

    def test_strategy_has_unique_identity(self):
        result = run_strategy_backtest(sample_bars(), "asian")
        self.assertEqual(result["key"], "asian")
        self.assertEqual(result["mark"], "🟣")


if __name__ == "__main__":
    unittest.main()
