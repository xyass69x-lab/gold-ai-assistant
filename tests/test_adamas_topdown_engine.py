import unittest
from unittest.mock import patch
from datetime import datetime, timezone

from app.adamas_topdown_engine import _aggregate_calendar, _last_completed_week_bias, analyze_adamas_topdown


def make_week_bars(weeks=4):
    # Gold-like Monday-Friday sessions: 46 M30 candles per trading day.
    start = int(datetime(2026, 1, 5, tzinfo=timezone.utc).timestamp())  # Monday
    bars = []
    for week in range(weeks):
        for day in range(5):
            for half_hour in range(46):
                i = week * 230 + day * 46 + half_hour
                ts = start + week * 7 * 86400 + day * 86400 + half_hour * 1800
                price = 2500 + (i // 46) * 0.2 + (i % 46) * 0.001
                bars.append({
                    "timestamp": ts,
                    "open": price,
                    "high": price + 0.2,
                    "low": price - 0.2,
                    "close": price + 0.05,
                })
    return bars


class AdamasTopDownTests(unittest.TestCase):
    def test_weekly_bias_uses_only_one_last_completed_candle(self):
        weekly = [
            {"timestamp": 1, "open": 100, "close": 90, "high": 101, "low": 89},
            {"timestamp": 2, "open": 90, "close": 95, "high": 96, "low": 89},
        ]
        self.assertEqual(_last_completed_week_bias(weekly), "BUY")
        self.assertEqual(_last_completed_week_bias([weekly[0]]), "SELL")
        self.assertEqual(_last_completed_week_bias([]), "NEUTRAL")
        doji = {"timestamp": 3, "open": 95, "close": 95, "high": 96, "low": 94}
        self.assertEqual(_last_completed_week_bias([doji]), "NEUTRAL")

    def test_weekly_aggregation_accepts_normal_gold_weekend_closure(self):
        bars = make_week_bars(4)
        weekly = _aggregate_calendar(bars, 7 * 86400)
        # First history bucket and latest still-forming bucket are excluded.
        self.assertEqual(len(weekly), 2)
        self.assertTrue(all(datetime.fromtimestamp(x["timestamp"], timezone.utc).weekday() == 0 for x in weekly))

    def test_weekly_aggregation_excludes_partial_latest_week(self):
        bars = make_week_bars(4)[:-20]
        weekly = _aggregate_calendar(bars, 7 * 86400)
        self.assertEqual(len(weekly), 2)

    def test_weekly_aggregation_allows_one_missing_trading_day(self):
        bars = make_week_bars(4)
        # Remove one complete weekday from a completed middle week.
        missing_start = int(datetime(2026, 1, 19, tzinfo=timezone.utc).timestamp())
        bars = [b for b in bars if not missing_start <= b["timestamp"] < missing_start + 86400]
        weekly = _aggregate_calendar(bars, 7 * 86400)
        self.assertEqual(len(weekly), 2)

    def test_topdown_analyzer_reports_all_timeframes_without_lookahead_error(self):
        bars = make_week_bars(16)
        result = analyze_adamas_topdown(bars)
        self.assertIn(result["phase"], {
            "WAIT_W1_DIRECTION", "TOPDOWN_CONFLICT", "WAIT_M30_ADAMAS",
            "M30_AGAINST_W1", "READY", "INSUFFICIENT_HISTORY",
            "WAIT_M15_M5_CONFIRMATION", "LOWER_TIMEFRAME_CONFLICT"
        })
        if "timeframe_biases" in result.get("diagnostics", {}):
            self.assertEqual(
                set(result["diagnostics"]["timeframe_biases"]),
                {"w1", "d1", "h4", "h1", "m30", "m15", "m5"}
            )


    def test_one_opposing_intermediate_timeframe_does_not_veto_single_entry(self):
        bars = make_week_bars(16)
        weekly = [{"timestamp": 1, "open": 100, "close": 90, "high": 101, "low": 89}]
        with patch("app.adamas_topdown_engine._aggregate_calendar",
                   side_effect=lambda data, seconds: weekly if seconds == 604800 else [bars[0]] * 40), \
             patch("app.adamas_topdown_engine._aggregate", return_value=[bars[0]] * 50), \
             patch("app.adamas_topdown_engine._timeframe_bias",
                   side_effect=["SELL", "BUY", "NEUTRAL", "NEUTRAL", "SELL", "NEUTRAL"]), \
             patch("app.adamas_topdown_engine.analyze_adamas_context",
                   return_value={"side": "SELL", "phase": "READY", "score": 80}):
            result = analyze_adamas_topdown(bars, bars[-200:], bars[-300:])
        self.assertEqual(result["side"], "SELL")
        self.assertEqual(result["phase"], "READY")
        self.assertEqual(result["diagnostics"]["opposing_timeframes"], ["h4"])
        self.assertEqual(result["diagnostics"]["supporting_timeframes"], ["d1", "m15"])

    def test_m15_or_m5_confirmation_is_required_but_neutral_other_frames_are_allowed(self):
        bars = make_week_bars(16)
        weekly = [{"timestamp": 1, "open": 100, "close": 90, "high": 101, "low": 89}]
        with patch("app.adamas_topdown_engine._aggregate_calendar",
                   side_effect=lambda data, seconds: weekly if seconds == 604800 else [bars[0]] * 40), \
             patch("app.adamas_topdown_engine._aggregate", return_value=[bars[0]] * 50), \
             patch("app.adamas_topdown_engine._timeframe_bias",
                   side_effect=["NEUTRAL", "NEUTRAL", "NEUTRAL", "NEUTRAL", "SELL", "NEUTRAL"]), \
             patch("app.adamas_topdown_engine.analyze_adamas_context",
                   return_value={"side": "SELL", "phase": "READY", "score": 80}):
            result = analyze_adamas_topdown(bars, bars[-200:], bars[-300:])
        self.assertEqual(result["side"], "SELL")
        self.assertEqual(result["diagnostics"]["confirmation_score"], 1)

    def test_without_any_lower_timeframe_support_no_entry_is_created(self):
        bars = make_week_bars(16)
        weekly = [{"timestamp": 1, "open": 100, "close": 90, "high": 101, "low": 89}]
        with patch("app.adamas_topdown_engine._aggregate_calendar",
                   side_effect=lambda data, seconds: weekly if seconds == 604800 else [bars[0]] * 40), \
             patch("app.adamas_topdown_engine._aggregate", return_value=[bars[0]] * 50), \
             patch("app.adamas_topdown_engine._timeframe_bias",
                   side_effect=["SELL", "SELL", "NEUTRAL", "NEUTRAL", "BUY", "NEUTRAL"]), \
             patch("app.adamas_topdown_engine.analyze_adamas_context",
                   return_value={"side": "SELL", "phase": "READY", "score": 80}):
            result = analyze_adamas_topdown(bars, bars[-200:], bars[-300:])
        self.assertIsNone(result["side"])
        self.assertEqual(result["phase"], "WAIT_TIMEFRAME_CONFIRMATION")


if __name__ == "__main__":
    unittest.main()
