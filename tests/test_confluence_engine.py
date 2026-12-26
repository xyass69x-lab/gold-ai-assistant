import unittest

from app.confluence_engine import analyze_confluence


def make_bars(count, seconds, rising=True, last_bearish=False):
    bars = []
    price = 2000.0
    for i in range(count):
        move = 0.08 if rising else -0.08
        op = price
        close = price + move
        if last_bearish and i == count - 1:
            close = price - 0.12
        bars.append({
            "timestamp": 1_800_000_000 + i * seconds,
            "open": op,
            "high": max(op, close) + 0.12,
            "low": min(op, close) - 0.12,
            "close": close,
            "volume": 1,
        })
        price = close
    return bars


class ConfluenceTests(unittest.TestCase):
    def test_requires_sufficient_closed_history(self):
        data = {
            "checked_at": "2027-01-01T00:00:00+00:00",
            "m5": make_bars(20, 300),
            "m15": make_bars(20, 900),
            "h1": make_bars(20, 3600),
        }
        result = analyze_confluence(data, "BUY", 2002.0)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "insufficient_closed_history")

    def test_m15_confirmation_candle_must_match_candidate_direction(self):
        data = {
            "checked_at": "2027-01-20T00:00:00+00:00",
            "m5": make_bars(80, 300),
            "m15": make_bars(220, 900, rising=True, last_bearish=True),
            "h1": make_bars(40, 3600),
        }
        result = analyze_confluence(data, "BUY", 2020.0)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "m15_confirmation_candle_failed")


if __name__ == "__main__":
    unittest.main()
