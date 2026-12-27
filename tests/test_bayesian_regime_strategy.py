import unittest

from app.bayesian_regime_strategy import (
    _emission_likelihood, _simulate, bayesian_regime_probabilities,
    run_bayesian_backtest,
)


class BayesianRegimeStrategyTests(unittest.TestCase):
    def test_emission_likelihood_is_positive(self):
        values = _emission_likelihood((0.8, 0.15))
        self.assertEqual(len(values), 3)
        self.assertTrue(all(v > 0 for v in values))

    def test_forward_probabilities_sum_to_one(self):
        bars = []
        price = 2000.0
        for i in range(260):
            price += 0.25
            bars.append({"timestamp": i * 1800, "open": price - 0.1,
                         "high": price + 0.4, "low": price - 0.4,
                         "close": price})
        p = bayesian_regime_probabilities(bars, 250)
        self.assertAlmostEqual(sum(p.values()), 1.0, places=8)
        self.assertTrue(all(0 <= x <= 1 for x in p.values()))

    def test_simulator_stop_first_when_both_touched(self):
        bars = [{"low": 98.0, "high": 103.0, "close": 100.0}]
        r, _, outcome = _simulate(bars, 0, "BUY", 100.0, 1.25, 1.0, 1)
        self.assertEqual(r, -1.0)
        self.assertEqual(outcome, "SL")

    def test_backtest_requires_sufficient_history(self):
        with self.assertRaises(ValueError):
            run_bayesian_backtest([{"open": 1, "high": 1, "low": 1, "close": 1}] * 100)


if __name__ == "__main__":
    unittest.main()
