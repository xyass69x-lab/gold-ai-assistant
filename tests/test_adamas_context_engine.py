import unittest
from datetime import datetime, timezone

from app.adamas_context_engine import (
    analyze_adamas_context,
    run_adamas_context_backtest,
    _confirmed_pivots,
    _aggregate,
)


def make_bars(count=120):
    start = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())
    bars = []
    for i in range(count):
        close = 2500 + (i % 8) * 0.15
        bars.append({
            "timestamp": start + i * 1800,
            "open": close - 0.05,
            "high": close + 0.35,
            "low": close - 0.35,
            "close": close,
        })
    return bars


class AdamasContextEngineTests(unittest.TestCase):
    def test_requires_minimum_history(self):
        result = analyze_adamas_context(make_bars(50))
        self.assertIsNone(result["side"])
        self.assertEqual(result["phase"], "INSUFFICIENT_HISTORY")

    def test_confirmed_pivot_is_not_available_before_right_bars(self):
        bars = make_bars(20)
        bars[10]["high"] = 3000
        highs, _ = _confirmed_pivots(bars[:12], left=2, right=2)
        self.assertFalse(any(x["index"] == 10 for x in highs))
        highs, _ = _confirmed_pivots(bars[:13], left=2, right=2)
        self.assertTrue(any(x["index"] == 10 for x in highs))


    def test_timeframe_aggregation_uses_utc_clock_boundaries(self):
        bars = make_bars(20)
        # Shift the sample start by one M30 candle: array-offset grouping
        # would create false H1/H4 candles crossing real clock boundaries.
        for bar in bars:
            bar["timestamp"] += 1800
        h1 = _aggregate(bars, 2)
        h4 = _aggregate(bars, 8)
        self.assertTrue(h1)
        self.assertTrue(h4)
        self.assertEqual(h1[0]["timestamp"] % 3600, 0)
        self.assertEqual(h4[0]["timestamp"] % 14400, 0)
        self.assertEqual(h1[0]["timestamp"], bars[1]["timestamp"])
        self.assertEqual(h4[0]["timestamp"], bars[7]["timestamp"])


    def test_vidm_rejects_unreclaimed_sweep_wicks(self):
        bars = [
            {"open": 10.0, "high": 11.0, "low": 9.0, "close": 10.0},
            {"open": 10.0, "high": 10.5, "low": 8.0, "close": 8.5},
            {"open": 8.5, "high": 9.5, "low": 8.2, "close": 9.0},
        ]
        from app.adamas_context_engine import _vidm
        self.assertIsNone(_vidm(bars, "BUY"))
        self.assertIsNone(_vidm(bars, "SELL"))

    def test_vidm_accepts_reclaim_then_directional_break(self):
        bars = [
            {"open": 10.0, "high": 11.0, "low": 9.0, "close": 10.0},
            {"open": 9.2, "high": 10.0, "low": 8.8, "close": 9.2},
            {"open": 9.2, "high": 10.5, "low": 9.0, "close": 10.2},
        ]
        from app.adamas_context_engine import _vidm
        self.assertEqual(_vidm(bars, "BUY"), 1)

    def test_timeframe_alignment_reports_partial_matches_separately(self):
        from app.adamas_context_engine import _timeframe_alignment
        result = _timeframe_alignment("SELL", "SELL", "NEUTRAL", "BUY", "SELL")
        self.assertTrue(result["ltf_matches"])
        self.assertFalse(result["h1_matches"])
        self.assertFalse(result["h4_matches"])
        self.assertTrue(result["primary_structure_matches"])
        self.assertFalse(result["all_three_aligned"])
        self.assertEqual(result["matching_directional_timeframes"], 1)
        self.assertFalse(result["h4_not_opposing"])

    def test_analyzer_returns_diagnostic_phase_without_forcing_trade(self):
        result = analyze_adamas_context(make_bars())
        self.assertIn("phase", result)
        self.assertIn("side", result)
        self.assertTrue(result["side"] is None or result["side"] in ("BUY", "SELL"))

    def test_oos_backtest_reports_phase_counts_and_metrics(self):
        result = run_adamas_context_backtest(make_bars(520))
        self.assertEqual(result["split_index"], 364)
        self.assertGreater(result["oos_candles_evaluated"], 0)
        self.assertIn("phase_counts", result)
        self.assertIn("profit_factor", result)

    def test_ready_signal_has_ordered_risk_levels(self):
        # This assertion is conditional because the synthetic series is not
        # intended to manufacture a valid institutional-looking setup.
        result = analyze_adamas_context(make_bars())
        if result.get("side") == "BUY":
            self.assertLess(result["stop"], result["entry"])
            self.assertGreater(result["tp1"], result["entry"])
            self.assertGreater(result["tp2"], result["tp1"])
        elif result.get("side") == "SELL":
            self.assertGreater(result["stop"], result["entry"])
            self.assertLess(result["tp1"], result["entry"])
            self.assertLess(result["tp2"], result["tp1"])


if __name__ == "__main__":
    unittest.main()
