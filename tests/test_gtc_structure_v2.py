import unittest

from app.gtc_structure_v2 import (
    POINT_SIZE, STOP_POINTS, TP1_POINTS, TP2_POINTS,
    analyze_gtc_structure, format_gtc_signal,
)
from app.gtc_structure_v2_backtest import _simulate, run_gtc_backtest


class GTCStructureV2Tests(unittest.TestCase):
    def test_fixed_gold_point_settings(self):
        self.assertEqual(POINT_SIZE, 0.10)
        self.assertEqual(STOP_POINTS, 90)
        self.assertEqual(TP1_POINTS, 100)
        self.assertEqual(TP2_POINTS, 150)

    def test_tp2_closes_two_equal_halves(self):
        bars = [{
            "timestamp": 1_800_000_000, "open": 2000.0,
            "high": 2016.0, "low": 1998.0, "close": 2014.0,
        }]
        net, exit_index, outcome, tp1_hit = _simulate(bars, 0, "BUY")
        self.assertEqual(net, 125.0)
        self.assertEqual(exit_index, 0)
        self.assertEqual(outcome, "TP2")
        self.assertTrue(tp1_hit)

    def test_stop_has_priority_when_stop_and_targets_touch_same_candle(self):
        bars = [{
            "timestamp": 1_800_000_000, "open": 2000.0,
            "high": 2016.0, "low": 1990.0, "close": 2008.0,
        }]
        net, _, outcome, tp1_hit = _simulate(bars, 0, "BUY")
        self.assertEqual(net, -90.0)
        self.assertEqual(outcome, "SL")
        self.assertFalse(tp1_hit)

    def test_after_tp1_then_stop_only_second_half_loses(self):
        bars = [
            {"timestamp": 1_800_000_000, "open": 2000.0,
             "high": 2011.0, "low": 1998.0, "close": 2010.0},
            {"timestamp": 1_800_000_300, "open": 2010.0,
             "high": 2012.0, "low": 1990.0, "close": 1995.0},
        ]
        net, exit_index, outcome, tp1_hit = _simulate(bars, 0, "BUY")
        self.assertEqual(net, 5.0)
        self.assertEqual(exit_index, 1)
        self.assertEqual(outcome, "SL")
        self.assertTrue(tp1_hit)

    def test_backtest_runs_on_flat_history_without_inventing_signals(self):
        start = 1_800_000_000
        m5 = [{
            "timestamp": start + i * 300, "open": 2000.0,
            "high": 2001.0, "low": 1999.0, "close": 2000.0,
        } for i in range(3200)]
        m15 = [{
            "timestamp": start + i * 900, "open": 2000.0,
            "high": 2001.0, "low": 1999.0, "close": 2000.0,
        } for i in range(1100)]
        h1 = [{
            "timestamp": start + i * 3600, "open": 2000.0,
            "high": 2001.0, "low": 1999.0, "close": 2000.0,
        } for i in range(300)]
        result = run_gtc_backtest({"m5": m5, "m15": m15, "h1": h1, "source": "unit-test"})
        self.assertEqual(result["full"]["trades"], 0)
        self.assertEqual(result["settings"]["partial_per_target_pct"], 50)

    def test_live_formatter_shows_only_two_targets(self):
        signal = {
            "side": "BUY", "confidence": 91, "timeframe": "H1 / M15 / M5",
            "entry": 2000.0, "stop_loss": 1991.0, "tp1": 2010.0,
            "tp2": 2015.0, "reason": "confirmed",
        }
        message = format_gtc_signal(signal)
        self.assertIn("TP1: 2010.0", message)
        self.assertIn("TP2: 2015.0", message)
        self.assertNotIn("TP3", message)


if __name__ == "__main__":
    unittest.main()
