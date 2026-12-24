import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from app import market_data


class MarketDataParsingTests(unittest.TestCase):
    def test_parse_compact_xaus_ohlc_point(self):
        bar = market_data._validate_bar({
            "t": 1_800_000_000,
            "o": 4000,
            "h": 4010,
            "l": 3995,
            "c": 4005,
            "v": None,
        })
        self.assertEqual(bar["timestamp"], 1_800_000_000)
        self.assertEqual(bar["open"], 4000)
        self.assertEqual(bar["high"], 4010)
        self.assertEqual(bar["low"], 3995)
        self.assertEqual(bar["close"], 4005)

    def test_parse_millisecond_timestamp(self):
        bar = market_data._validate_bar({
            "timestamp": 1_800_000_000_000,
            "open": 4000,
            "high": 4010,
            "low": 3990,
            "close": 4002,
        })
        self.assertEqual(bar["timestamp"], 1_800_000_000)

    def test_reject_invalid_ohlc(self):
        self.assertIsNone(market_data._validate_bar({
            "t": 1_800_000_000, "o": 4000, "h": 3990,
            "l": 3980, "c": 4001,
        }))

    def test_documented_points_array(self):
        points = [{"t": 1_800_000_000, "o": 1, "h": 2, "l": 1, "c": 2}]
        self.assertEqual(market_data._point_list({"points": points}), points)

    def test_reject_stale_provider_state(self):
        with self.assertRaises(market_data.MarketDataError):
            market_data._point_list({
                "points": [],
                "data_state": {"status": "stale"},
            })


class MarketDataAggregationTests(unittest.TestCase):
    def test_only_complete_buckets_are_resampled(self):
        bars = []
        start = 1_800_000_000
        for i in (0, 300, 600, 1200):
            bars.append({
                "timestamp": start + i,
                "open": 100 + i / 300,
                "high": 102 + i / 300,
                "low": 99 + i / 300,
                "close": 101 + i / 300,
                "volume": None,
            })
        result = market_data.resample_candles(bars, 300, 900)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["timestamp"], (start // 900) * 900)


class MarketDataFetchTests(unittest.TestCase):
    @staticmethod
    def _bars(start, count, seconds):
        return [{
            "timestamp": start + i * seconds,
            "open": 4000 + i * 0.01,
            "high": 4002 + i * 0.01,
            "low": 3998 + i * 0.01,
            "close": 4001 + i * 0.01,
            "volume": None,
        } for i in range(count)]

    def test_xaus_503_uses_cached_snapshot_for_existing_freshness_checks(self):
        now = 1_800_000_000
        cached_bars = self._bars(int(now) - 240 * 3600, 240, 3600)
        key = ("1h", "3mo")
        old_cache = market_data._CACHE.get(key)
        market_data._CACHE[key] = {
            "fetched_at": now - 600,
            "expires_at": now - 1,
            "candles": cached_bars,
        }
        response = Mock()
        response.status_code = 503
        try:
            with patch.object(market_data.requests, "get", return_value=response):
                result = market_data._fetch_chart("1h", "3mo", 60)
            self.assertEqual(result, cached_bars)
        finally:
            if old_cache is None:
                market_data._CACHE.pop(key, None)
            else:
                market_data._CACHE[key] = old_cache

    def test_xaus_503_uses_twelve_data_when_process_cache_is_empty(self):
        key = ("1h", "3mo")
        old_cache = market_data._CACHE.pop(key, None)
        xaus_response = Mock()
        xaus_response.status_code = 503
        fallback_response = Mock()
        fallback_response.status_code = 200
        fallback_response.json.return_value = {
            "meta": {"symbol": "XAU/USD"},
            "values": [{
                "datetime": "2026-12-24 08:00:00",
                "open": "4000", "high": "4010",
                "low": "3990", "close": "4005", "volume": "10",
            }],
        }
        try:
            with patch.dict("os.environ", {"TWELVE_DATA_API_KEY": "test-key"}), \
                 patch.object(market_data.requests, "get",
                              side_effect=[xaus_response, fallback_response]):
                result = market_data._fetch_chart("1h", "3mo", 60)
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0]["close"], 4005.0)
            self.assertEqual(market_data._CACHE[key]["candles"], result)
        finally:
            market_data._CACHE.pop(key, None)
            if old_cache is not None:
                market_data._CACHE[key] = old_cache

    def test_builds_all_timeframes_from_xaus_history(self):
        now = datetime(2026, 11, 25, tzinfo=timezone.utc).timestamp()
        m5 = self._bars(int(now) - 1200 * 300, 1200, 300)
        h1 = self._bars(int(now) - 240 * 3600, 240, 3600)

        def fake_fetch(interval, period_range, cache_seconds, force=False):
            return m5 if interval == "5m" else h1

        with patch.object(market_data, "_fetch_chart", side_effect=fake_fetch):
            data = market_data.fetch_market_data(now=now, include_live_quote=False)

        self.assertEqual(data["source"], market_data.SOURCE_NAME)
        self.assertGreaterEqual(len(data["m5"]), 500)
        self.assertGreaterEqual(len(data["m15"]), 220)
        self.assertGreaterEqual(len(data["h1"]), 60)
        self.assertGreaterEqual(len(data["h4"]), 50)
        self.assertEqual(data["m5_age_seconds"], 0)

    def test_stale_m5_data_fails_closed(self):
        now = datetime(2026, 11, 25, tzinfo=timezone.utc).timestamp()
        m5 = self._bars(int(now) - 1200 * 300 - 3600, 1200, 300)
        h1 = self._bars(int(now) - 240 * 3600, 240, 3600)

        def fake_fetch(interval, period_range, cache_seconds, force=False):
            return m5 if interval == "5m" else h1

        with patch.object(market_data, "_fetch_chart", side_effect=fake_fetch):
            with self.assertRaises(market_data.MarketDataError):
                market_data.fetch_market_data(now=now, include_live_quote=False)


    def test_fresh_independent_spot_quote_is_parsed(self):
        now = 1_800_000_000
        as_of = datetime.fromtimestamp(now - 12, timezone.utc).isoformat()
        response = Mock()
        response.status_code = 200
        response.json.return_value = {
            "bid": 4012.4, "ask": 4012.6, "mid": 4012.5,
            "lastQuoteAt": as_of, "quoteAgeSeconds": 12,
            "marketState": "open", "stale": False, "source": "MT5 test feed",
        }
        with patch.object(market_data.requests, "get", return_value=response):
            quote = market_data.fetch_live_price(now=now)
        self.assertEqual(quote["price"], 4012.5)
        self.assertLessEqual(quote["age_seconds"], 12)
        self.assertEqual(quote["source"], "MT5 test feed")

    def test_stale_independent_spot_quote_is_rejected(self):
        now = 1_800_000_000
        as_of = datetime.fromtimestamp(now - 240, timezone.utc).isoformat()
        response = Mock()
        response.status_code = 200
        response.json.return_value = {
            "bid": 4012.4, "ask": 4012.6, "mid": 4012.5,
            "lastQuoteAt": as_of, "quoteAgeSeconds": 240,
            "marketState": "open", "stale": True, "source": "MT5 test feed",
        }
        with patch.object(market_data.requests, "get", return_value=response):
            with self.assertRaises(market_data.MarketDataError):
                market_data.fetch_live_price(now=now)


    def test_biquote_m5_parser_uses_only_closed_fresh_bars(self):
        now = 1_800_000_000
        def row(ts, is_open=False):
            stamp = datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")
            return {
                "openTime": stamp, "open": 4000.0, "high": 4002.0,
                "low": 3998.0, "close": 4001.0, "tickVolume": 20,
                "isOpen": is_open,
            }
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"bars": [
            row(now, True), row(now - 300), row(now - 600),
        ]}
        with patch.object(market_data.requests, "get", return_value=response):
            bars, age = market_data._fetch_biquote_m5(now, min_bars=2)
        self.assertEqual(len(bars), 2)
        self.assertEqual(age, 0)
        self.assertEqual(bars[-1]["timestamp"], now - 300)

    def test_biquote_m5_accepts_recently_closed_candle_with_fresh_quote_window(self):
        now = 1_800_000_000
        stamp = datetime.fromtimestamp(now - 571, timezone.utc).isoformat().replace("+00:00", "Z")
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"bars": [{
            "openTime": stamp, "open": 4000.0, "high": 4002.0,
            "low": 3998.0, "close": 4001.0, "tickVolume": 20,
            "isOpen": False,
        }]}
        with patch.object(market_data.requests, "get", return_value=response):
            bars, age = market_data._fetch_biquote_m5(now, min_bars=1)
        self.assertEqual(len(bars), 1)
        self.assertEqual(age, 271)

    def test_biquote_m5_rejects_late_candle(self):
        now = 1_800_000_000
        stamp = datetime.fromtimestamp(now - 1200, timezone.utc).isoformat().replace("+00:00", "Z")
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"bars": [{
            "openTime": stamp, "open": 4000.0, "high": 4002.0,
            "low": 3998.0, "close": 4001.0, "tickVolume": 20,
            "isOpen": False,
        }]}
        with patch.object(market_data.requests, "get", return_value=response):
            with self.assertRaises(market_data.MarketDataError):
                market_data._fetch_biquote_m5(now, min_bars=1)

    def test_live_market_data_separates_biquote_m5_from_xaus_higher_timeframes(self):
        now = 1_800_000_000
        m5 = self._bars(int(now) - 1200 * 300, 1200, 300)
        m15 = self._bars(int(now) - 220 * 900, 220, 900)
        h1 = self._bars(int(now) - 240 * 3600, 240, 3600)

        def fake_chart(interval, period_range, cache_seconds, force=False):
            return h1 if interval == "1h" else m15

        quote = {
            "price": 4001.0, "bid": 4000.9, "ask": 4001.1,
            "age_seconds": 1, "source": "test MT5",
        }
        with patch.object(market_data, "_fetch_biquote_m5", return_value=(m5, 0)) as live_m5, \
             patch.object(market_data, "_fetch_chart", side_effect=fake_chart), \
             patch.object(market_data, "fetch_live_price", return_value=quote):
            data = market_data.fetch_market_data(now=now, include_live_quote=True)

        live_m5.assert_called_once()
        self.assertIn("BiQuote M5", data["source"])
        self.assertIn("XAUS M15/H1/H4", data["source"])
        self.assertEqual(len(data["m15"]), 220)
        self.assertEqual(data["live_quote"]["price"], 4001.0)


if __name__ == "__main__":
    unittest.main()
