import unittest
from app.fib_supply_demand import (
    _confirmed_pivots, _simulate_trade, run_fib_supply_demand_backtest
)


def make_bars(n=520):
    bars = []
    price = 2300.0
    for i in range(n):
        # Smooth alternating legs with small candle ranges and deterministic volume.
        phase = (i // 35) % 2
        drift = 1.8 if phase == 0 else -1.6
        op = price
        close = op + drift
        bars.append({
            "timestamp": 1767225600 + i * 1800,
            "open": op, "high": max(op, close) + 0.8,
            "low": min(op, close) - 0.8, "close": close,
            "volume": 100 + (i % 7) * 5,
        })
        price = close
    return bars


class FibSupplyDemandTests(unittest.TestCase):
    def test_pivots_are_emitted_on_confirmation_bar_not_pivot_bar(self):
        bars = [
            {"high": 10, "low": 5}, {"high": 12, "low": 6},
            {"high": 15, "low": 7}, {"high": 13, "low": 8},
            {"high": 11, "low": 7}, {"high": 10, "low": 6},
            {"high": 9, "low": 5},
        ]
        events = _confirmed_pivots(bars, left=2, right=2)
        self.assertTrue(any(kind == "H" and pivot_i == 2 for kind, pivot_i, _ in events[4]))

    def test_buy_tp1_then_break_even_locks_half_tp1(self):
        bars = [
            {"low": 99.2, "high": 101.6, "close": 101.0},
            {"low": 99.9, "high": 100.5, "close": 100.1},
        ]
        result = _simulate_trade(bars, 0, "BUY", 100.0, 99.0, 1.0, cost_r=0.05)
        self.assertAlmostEqual(result["net_r"], 0.70)
        self.assertTrue(result["tp1_hit"])
        self.assertEqual(result["outcome"], "BE")

    def test_stop_first_when_stop_and_target_hit_same_bar(self):
        bars = [{"low": 98.8, "high": 101.6, "close": 100.5}]
        result = _simulate_trade(bars, 0, "BUY", 100.0, 99.0, 1.0, cost_r=0.05)
        self.assertAlmostEqual(result["net_r"], -1.05)
        self.assertFalse(result["tp1_hit"])

    def test_backtest_returns_chronological_sections(self):
        result = run_fib_supply_demand_backtest(make_bars(), cost_r=0.05)
        self.assertEqual(result["bars"], 520)
        self.assertIn("out_of_sample", result)
        self.assertIn("profit_factor", result["out_of_sample"])


if __name__ == "__main__":
    unittest.main()
