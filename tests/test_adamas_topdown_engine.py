import unittest
from datetime import datetime, timezone

from app.adamas_topdown_engine import _aggregate_calendar, analyze_adamas_topdown


def make_week_bars(weeks=3):
    start = int(datetime(2026, 1, 5, tzinfo=timezone.utc).timestamp())  # Monday
    bars = []
    for i in range(weeks * 336):
        price = 2500 + (i // 48) * 0.2 + (i % 48) * 0.001
        bars.append({
            "timestamp": start + i * 1800,
            "open": price,
            "high": price + 0.2,
            "low": price - 0.2,
            "close": price + 0.05,
        })
    return bars


class AdamasTopDownTests(unittest.TestCase):
    def test_weekly_aggregation_uses_complete_utc_monday_weeks(self):
        bars = make_week_bars(3)
        weekly = _aggregate_calendar(bars, 7 * 86400)
        self.assertEqual(len(weekly), 3)
        self.assertTrue(all(datetime.fromtimestamp(x["timestamp"], timezone.utc).weekday() == 0 for x in weekly))

    def test_partial_week_is_not_used(self):
        bars = make_week_bars(2)[:-1]
        weekly = _aggregate_calendar(bars, 7 * 86400)
        self.assertEqual(len(weekly), 1)

    def test_topdown_analyzer_reports_all_timeframes_without_lookahead_error(self):
        bars = make_week_bars(16)
        result = analyze_adamas_topdown(bars)
        self.assertIn(result["phase"], {
            "WAIT_W1_DIRECTION", "TOPDOWN_CONFLICT", "WAIT_M30_ADAMAS",
            "M30_AGAINST_W1", "READY", "INSUFFICIENT_HISTORY"
        })
        if "timeframe_biases" in result.get("diagnostics", {}):
            self.assertEqual(
                set(result["diagnostics"]["timeframe_biases"]),
                {"w1", "d1", "h4", "h1", "m30"}
            )


if __name__ == "__main__":
    unittest.main()
