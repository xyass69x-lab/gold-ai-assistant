import csv
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.historical_data import Candle, load_csv, resample, write_csv


class HistoricalDataTests(unittest.TestCase):
    def setUp(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.rows = [
            Candle(start + timedelta(minutes=i), 100+i, 102+i, 99+i, 101+i, 2)
            for i in range(30)
        ]

    def test_m5_aggregates_complete_bars(self):
        bars = resample(self.rows, 5)
        self.assertEqual(len(bars), 6)
        self.assertEqual(bars[0].open, 100)
        self.assertEqual(bars[0].close, 105)
        self.assertEqual(bars[0].high, 106)
        self.assertEqual(bars[0].low, 99)
        self.assertEqual(bars[0].volume, 10)

    def test_m30_aggregates_complete_bar(self):
        bars = resample(self.rows, 30)
        self.assertEqual(len(bars), 1)
        self.assertEqual(bars[0].close, 130)

    def test_incomplete_bar_is_discarded(self):
        bars = resample(self.rows[:29], 30)
        self.assertEqual(bars, [])

    def test_csv_round_trip(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "m1.csv"
            write_csv(self.rows, path)
            loaded = load_csv(path)
            self.assertEqual(len(loaded), 30)
            self.assertEqual(loaded[0].timestamp, self.rows[0].timestamp)

    def test_duplicate_timestamps_keep_last_row(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "m1.csv"
            with path.open("w", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(["timestamp", "open", "high", "low", "close"])
                writer.writerow(["2026-01-01T00:00:00Z", 100, 102, 99, 101])
                writer.writerow(["2026-01-01T00:00:00Z", 101, 103, 100, 102])
            loaded = load_csv(path)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].close, 102)


if __name__ == "__main__":
    unittest.main()
