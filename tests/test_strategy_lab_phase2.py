import unittest
from app.strategy_lab_phase2 import run_phase2_grid, _simulate_variant


def sample_bars(n=520):
    bars = []
    price = 2000.0
    for i in range(n):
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


class PhaseTwoLabTests(unittest.TestCase):
    def test_grid_has_18_variants_per_strategy(self):
        results = run_phase2_grid(sample_bars())
        self.assertEqual(set(results), {"vwap_ema", "structural", "asian"})
        for item in results.values():
            self.assertEqual(len(item["variants"]), 18)
            for variant in item["variants"]:
                self.assertIn(variant["filter"], ("base", "strict"))
                self.assertIn(variant["stop"], ("baseline", "atr_1.2", "atr_1.5"))
                self.assertIn(variant["tp1_r"], (1.0, 1.5, 2.0))
                self.assertIn("net_r", variant["out_of_sample"])

    def test_tp1_breakeven_is_success_at_selected_multiple(self):
        bars = [
            {"open":100.0,"high":102.1,"low":100.2,"close":101.8},
            {"open":101.8,"high":101.9,"low":100.0,"close":100.8},
        ]
        _, _, outcome, tp1_hit = _simulate_variant(
            bars, 0, "BUY", 100.0, 1.0, 2.0, 2.5, 0.05
        )
        self.assertEqual(outcome, "BE")
        self.assertTrue(tp1_hit)


if __name__ == "__main__":
    unittest.main()
