import csv
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.historical_data import Candle, align_bid_ask, load_csv, resample, write_csv


class HistoricalDataTests(unittest.TestCase):
    def setUp(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.rows = [Candle(start + timedelta(minutes=i), 100+i, 102+i, 99+i, 101+i, 2) for i in range(30)]

    def test_m5_aggregates_complete_bars(self):
        bars = resample(self.rows, 5)
        self.assertEqual(len(bars), 6)
        self.assertEqual((bars[0].open, bars[0].close, bars[0].high, bars[0].low, bars[0].volume), (100, 105, 106, 99, 10))

    def test_m30_aggregates_complete_bar(self):
        self.assertEqual(resample(self.rows, 30)[0].close, 130)

    def test_incomplete_bar_is_discarded(self):
        self.assertEqual(resample(self.rows[:29], 30), [])

    def test_missing_interior_minute_invalidates_bar(self):
        rows = self.rows[:4] + self.rows[5:6]
        self.assertEqual(resample(rows, 5), [])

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
            self.assertEqual(load_csv(path)[0].close, 102)

    def test_bid_ask_alignment_and_spread_diagnostics(self):
        bid = self.rows[:3]
        ask = [Candle(c.timestamp, c.open+0.3, c.high+0.3, c.low+0.3, c.close+0.3, c.volume) for c in bid]
        aligned, diag = align_bid_ask(bid, ask)
        self.assertEqual(len(aligned), 3)
        self.assertEqual(diag["alignment_policy"], "inner_join")
        self.assertEqual(diag["bid_only_rows_excluded"], 0)
        self.assertEqual(diag["ask_only_rows_excluded"], 0)
        self.assertAlmostEqual(diag["spread_close_mean"], 0.3)

    def test_zero_and_wide_spreads_are_flagged_not_deleted(self):
        bid = self.rows[:3]
        ask = [
            bid[0],
            Candle(bid[1].timestamp, bid[1].open+3, bid[1].high+3, bid[1].low+3, bid[1].close+3),
            Candle(bid[2].timestamp, bid[2].open+11, bid[2].high+11, bid[2].low+11, bid[2].close+11),
        ]
        aligned, diag = align_bid_ask(bid, ask)
        self.assertEqual(len(aligned), 3)
        self.assertEqual(diag["zero_spread_all_ohlc_rows_flagged"], 1)
        self.assertEqual(diag["spread_close_rows_above_usd"]["2.0"], 2)
        self.assertEqual(diag["spread_close_rows_above_usd"]["5.0"], 1)
        self.assertEqual(diag["spread_close_rows_above_usd"]["10.0"], 1)

    def test_bid_ask_timestamp_mismatch_excludes_unmatched_rows(self):
        bid = self.rows[:3]
        ask = [self.rows[0], self.rows[2]]
        aligned, diag = align_bid_ask(bid, ask)
        self.assertEqual([pair[0].timestamp for pair in aligned], [self.rows[0].timestamp, self.rows[2].timestamp])
        self.assertEqual(diag["aligned_m1_rows"], 2)
        self.assertEqual(diag["bid_only_rows_excluded"], 1)
        self.assertEqual(diag["ask_only_rows_excluded"], 0)

    def test_ask_only_timestamp_is_excluded(self):
        bid = self.rows[:2]
        ask = self.rows[:2] + [self.rows[2]]
        aligned, diag = align_bid_ask(bid, ask)
        self.assertEqual(len(aligned), 2)
        self.assertEqual(diag["bid_only_rows_excluded"], 0)
        self.assertEqual(diag["ask_only_rows_excluded"], 1)

    def test_empty_intersection_fails(self):
        bid = self.rows[:1]
        ask = [self.rows[1]]
        with self.assertRaisesRegex(ValueError, "no aligned"):
            align_bid_ask(bid, ask)

    def test_ask_below_bid_fails_closed(self):
        bid = self.rows[:2]
        ask = [Candle(c.timestamp, c.open-0.1, c.high, c.low, c.close-0.1) for c in bid]
        with self.assertRaisesRegex(ValueError, "ASK below BID"):
            align_bid_ask(bid, ask)


if __name__ == "__main__":
    unittest.main()
