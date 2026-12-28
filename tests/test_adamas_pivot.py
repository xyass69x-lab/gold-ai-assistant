import unittest
from datetime import datetime, timezone

from app.adamas_pivot import _daily_pivots, run_adamas_backtest, analyze_adamas_pivot


class AdamasPivotTests(unittest.TestCase):
    def setUp(self):
        self.bars = []
        start = int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp())
        for i in range(520):
            close = 2600 + i * 0.08 + ((i % 9) - 4) * 0.7
            self.bars.append({
                "timestamp": start + i * 1800,
                "open": close - 0.25,
                "high": close + 1.1,
                "low": close - 1.1,
                "close": close,
            })

    def test_classic_and_camarilla_pivots(self):
        pivots = _daily_pivots(self.bars, datetime.fromtimestamp(
            self.bars[-1]["timestamp"], timezone.utc).date())
        self.assertIn("PP", pivots)
        self.assertIn("R1", pivots)
        self.assertIn("S1", pivots)
        self.assertIn("CR4", pivots)
        self.assertIn("CS4", pivots)
        self.assertAlmostEqual(pivots["PP"], (pivots["R1"] + pivots["S1"]) / 2)

    def test_analyzer_is_safe_on_valid_ohlc(self):
        result = analyze_adamas_pivot(self.bars)
        self.assertTrue(result is None or result.get("side") in (None, "BUY", "SELL"))

    def test_walk_forward_backtest_shape(self):
        result = run_adamas_backtest(self.bars)
        self.assertEqual(result["bars"], len(self.bars))
        self.assertEqual(result["split_index"], int(len(self.bars) * .70))
        self.assertIn("oos_trades", result)
        self.assertIn("profit_factor", result)


if __name__ == "__main__":
    unittest.main()
