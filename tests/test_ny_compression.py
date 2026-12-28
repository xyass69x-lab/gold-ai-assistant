import unittest
from datetime import datetime, timezone

from app.ny_compression import (
    _session_minute, _signal, _simulate_trade, aggregate_m5
)


class NewYorkCompressionTests(unittest.TestCase):
    def test_session_uses_new_york_dst(self):
        # July 6, 2026 at 12:00 UTC is 08:00 in New York (EDT).
        ts = int(datetime(2026, 7, 6, 12, 0, tzinfo=timezone.utc).timestamp())
        self.assertEqual(_session_minute(ts), ("2026-07-06", 8 * 60))

    def test_aggregate_m5_requires_five_consecutive_minutes(self):
        rows = []
        for minute in (0, 60, 120, 180, 240, 360):
            rows.append({
                "timestamp": minute, "open": 100.0, "high": 101.0,
                "low": 99.0, "close": 100.0,
                "bid_open": 99.9, "bid_high": 100.9, "bid_low": 98.9, "bid_close": 99.9,
                "ask_open": 100.1, "ask_high": 101.1, "ask_low": 99.1, "ask_close": 100.1,
            })
        self.assertEqual(len(aggregate_m5(rows)), 1)

    def test_compression_breakout_detects_upside_close(self):
        start = int(datetime(2026, 1, 5, 13, 0, tzinfo=timezone.utc).timestamp())
        bars = []
        for i in range(20):
            bars.append({
                "timestamp": start + i * 300, "open": 100.0,
                "high": 100.1, "low": 99.9, "close": 100.0,
            })
        bars.append({
            "timestamp": start + 20 * 300, "open": 100.0,
            "high": 101.1, "low": 99.95, "close": 101.0,
        })
        signal = _signal(bars, 20)
        self.assertIsNotNone(signal)
        self.assertEqual(signal["side"], "BUY")
        self.assertAlmostEqual(signal["risk"], 0.2)

    def test_stop_has_priority_when_stop_and_target_touch_same_minute(self):
        minute = {
            "timestamp": int(datetime(2026, 1, 5, 14, 0, tzinfo=timezone.utc).timestamp()),
            "bid_open": 100.0, "bid_high": 103.0, "bid_low": 98.0, "bid_close": 101.0,
            "ask_open": 100.2, "ask_high": 103.2, "ask_low": 98.2, "ask_close": 101.2,
        }
        signal = {"side": "BUY", "risk": 1.0}
        result = _simulate_trade([minute], 0, signal)
        self.assertEqual(result["exit"], "SL")
        self.assertEqual(result["r"], -1.0)


if __name__ == "__main__":
    unittest.main()
