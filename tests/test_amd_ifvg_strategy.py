import unittest

from app.amd_ifvg_strategy import DEFAULTS, _simulate, _valid_bar, run_backtest


class AMDIFVGTests(unittest.TestCase):
    def test_defaults_match_research_spec(self):
        self.assertEqual(DEFAULTS["range_bars"], 12)
        self.assertEqual(DEFAULTS["tp1_r"], 1.5)
        self.assertEqual(DEFAULTS["tp2_r"], 2.5)
        self.assertEqual(DEFAULTS["cost_r"], 0.05)

    def test_validates_ohlc_bar(self):
        self.assertTrue(_valid_bar({"open": 100, "high": 102, "low": 99, "close": 101}))
        self.assertFalse(_valid_bar({"open": 100, "high": 99, "low": 98, "close": 101}))

    def test_stop_has_priority_when_stop_and_target_share_bar(self):
        bars = [{"open": 100, "high": 102, "low": 98, "close": 101, "timestamp": 1}]
        signal = {"side": "BUY", "risk": 1.0}
        result = _simulate(bars, 0, signal, DEFAULTS)
        self.assertAlmostEqual(result["r"], -1.05)
        self.assertFalse(result["tp1_hit"])

    def test_requires_sufficient_history(self):
        with self.assertRaises(ValueError):
            run_backtest([])


if __name__ == "__main__":
    unittest.main()
