import unittest
from datetime import datetime, timezone

from app.adamas_pivot import run_adamas_backtest, analyze_adamas_pivot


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

    def test_analyzer_is_safe_on_valid_ohlc(self):
        result = analyze_adamas_pivot(self.bars)
        self.assertTrue(result is None or result.get("side") in (None, "BUY", "SELL"))

    def test_walk_forward_backtest_shape(self):
        result = run_adamas_backtest(self.bars)
        self.assertEqual(result["bars"], len(self.bars))
        self.assertEqual(result["split_index"], int(len(self.bars) * .70))
        self.assertIn("oos_trades", result)
        self.assertIn("profit_factor", result)
        self.assertIn("BUY_6_of_6", result["score_buckets"])
        analyzed = analyze_adamas_pivot(self.bars)
        if analyzed:
            self.assertNotIn("pivot_confluence", analyzed["factors"]["buy_conditions"])


if __name__ == "__main__":
    unittest.main()
