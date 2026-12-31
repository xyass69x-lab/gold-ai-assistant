"""Local, reproducible XAU/USD BID/ASK archive preparation.

Input files are normalized M1 CSVs with timestamp,open,high,low,close and
optional volume. Timestamps denote candle starts and are normalized to UTC.
BID and ASK are kept as separate price series; never synthesize one side.
"""
from __future__ import annotations

import argparse
import csv
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable


@dataclass(frozen=True)
class Candle:
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


def parse_timestamp(value: str) -> datetime:
    value = value.strip()
    if not value:
        raise ValueError("empty timestamp")
    try:
        number = float(value)
        if number > 10_000_000_000:
            number /= 1000.0
        return datetime.fromtimestamp(number, tz=timezone.utc)
    except ValueError:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)


def load_csv(path: str | Path) -> list[Candle]:
    rows: list[Candle] = []
    with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError("CSV has no header")
        fields = {name.strip().lower(): name for name in reader.fieldnames}
        required = {"timestamp", "open", "high", "low", "close"}
        missing = required - fields.keys()
        if missing:
            raise ValueError("missing columns: " + ", ".join(sorted(missing)))
        for line_no, row in enumerate(reader, start=2):
            try:
                candle = Candle(
                    parse_timestamp(row[fields["timestamp"]]),
                    float(row[fields["open"]]), float(row[fields["high"]]),
                    float(row[fields["low"]]), float(row[fields["close"]]),
                    float(row[fields["volume"]]) if "volume" in fields and row[fields["volume"]] else 0.0,
                )
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid row {line_no}: {exc}") from exc
            values = (candle.open, candle.high, candle.low, candle.close, candle.volume)
            if not all(__import__("math").isfinite(v) for v in values):
                raise ValueError(f"non-finite value at row {line_no}")
            if candle.volume < 0 or candle.high < max(candle.open, candle.close, candle.low) or candle.low > min(candle.open, candle.close, candle.high):
                raise ValueError(f"invalid OHLC/volume at row {line_no}")
            rows.append(candle)
    rows.sort(key=lambda item: item.timestamp)
    deduped: dict[datetime, Candle] = {}
    for candle in rows:
        deduped[candle.timestamp] = candle
    return list(deduped.values())


def resample(candles: Iterable[Candle], minutes: int) -> list[Candle]:
    if minutes not in (5, 30):
        raise ValueError("only M5 and M30 are supported")
    source = sorted(candles, key=lambda item: item.timestamp)
    buckets: dict[int, list[Candle]] = {}
    for candle in source:
        epoch = int(candle.timestamp.timestamp())
        bucket = epoch - epoch % (minutes * 60)
        buckets.setdefault(bucket, []).append(candle)
    output: list[Candle] = []
    for bucket, group in sorted(buckets.items()):
        expected = [bucket // 60 + i for i in range(minutes)]
        actual = [int(item.timestamp.timestamp()) // 60 for item in group]
        if actual != expected:
            continue
        output.append(Candle(
            datetime.fromtimestamp(bucket, tz=timezone.utc), group[0].open,
            max(item.high for item in group), min(item.low for item in group),
            group[-1].close, sum(item.volume for item in group),
        ))
    return output


def write_csv(candles: Iterable[Candle], path: str | Path) -> int:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with destination.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        for c in candles:
            writer.writerow([c.timestamp.isoformat().replace("+00:00", "Z"), c.open, c.high, c.low, c.close, c.volume])
            count += 1
    return count


def align_bid_ask(bid: list[Candle], ask: list[Candle]) -> tuple[list[tuple[Candle, Candle]], dict]:
    """Inner-join BID/ASK by UTC timestamp; report and exclude unmatched rows."""
    bid_map = {c.timestamp: c for c in bid}
    ask_map = {c.timestamp: c for c in ask}
    bid_only = bid_map.keys() - ask_map.keys()
    ask_only = ask_map.keys() - bid_map.keys()
    common = sorted(bid_map.keys() & ask_map.keys())
    if not common:
        raise ValueError("no aligned BID/ASK rows after timestamp inner join")

    aligned: list[tuple[Candle, Candle]] = []
    spreads: list[float] = []
    zero_spread_all_ohlc = 0
    spread_close_above = {2.0: 0, 5.0: 0, 10.0: 0}
    for stamp in common:
        b, a = bid_map[stamp], ask_map[stamp]
        if a.open < b.open or a.close < b.close:
            raise ValueError(f"ASK below BID at {stamp.isoformat()} (open/close)")
        ohlc_spreads = (a.open - b.open, a.high - b.high, a.low - b.low, a.close - b.close)
        if all(value == 0 for value in ohlc_spreads):
            zero_spread_all_ohlc += 1
        close_spread = a.close - b.close
        for threshold in spread_close_above:
            if close_spread > threshold:
                spread_close_above[threshold] += 1
        aligned.append((b, a))
        spreads.append(close_spread)

    diag = {
        "alignment_policy": "inner_join",
        "aligned_m1_rows": len(spreads),
        "bid_only_rows_excluded": len(bid_only),
        "ask_only_rows_excluded": len(ask_only),
        "spread_close_min": min(spreads),
        "spread_close_max": max(spreads),
        "spread_close_mean": sum(spreads) / len(spreads),
        "negative_close_spread_rows": sum(value < 0 for value in spreads),
        "zero_spread_all_ohlc_rows_flagged": zero_spread_all_ohlc,
        "spread_close_rows_above_usd": {str(k): v for k, v in spread_close_above.items()},
        "quality_policy": "zero-spread and wide-spread rows are flagged, never silently deleted",
    }
    return aligned, diag


def build_archive(bid_source: str | Path, output_dir: str | Path, ask_source: str | Path | None = None) -> dict:
    bid = load_csv(bid_source)
    output = Path(output_dir)
    manifest = {
        "provider": "user-supplied normalized CSV",
        "timestamp_timezone": "UTC",
        "timestamp_semantics": "M1 candle start",
        "bid_source": str(bid_source),
        "bid_m1_rows": len(bid),
        "mode": "bid_ask" if ask_source else "bid_only_research",
        "m5_rows": 0,
        "m30_rows": 0,
    }
    if not bid:
        raise ValueError("BID file contains no candles")
    if ask_source:
        ask = load_csv(ask_source)
        aligned, diag = align_bid_ask(bid, ask)
        bid = [pair[0] for pair in aligned]
        ask = [pair[1] for pair in aligned]
        manifest.update(diag)
        manifest["ask_source"] = str(ask_source)
        manifest["ask_m1_rows"] = len(ask)
        manifest["first_utc"] = bid[0].timestamp.isoformat()
        manifest["last_utc"] = bid[-1].timestamp.isoformat()
        for side, candles in (("BID", bid), ("ASK", ask)):
            write_csv(candles, output / f"XAUUSD_{side}_M1.csv")
            for minutes in (5, 30):
                bars = resample(candles, minutes)
                count = write_csv(bars, output / f"XAUUSD_{side}_M{minutes}.csv")
                manifest[f"{side.lower()}_m{minutes}_rows"] = count
        manifest["m5_rows"] = min(manifest["bid_m5_rows"], manifest["ask_m5_rows"])
        manifest["m30_rows"] = min(manifest["bid_m30_rows"], manifest["ask_m30_rows"])
        manifest["execution_realistic_inputs_available"] = True
    else:
        manifest["first_utc"] = bid[0].timestamp.isoformat()
        manifest["last_utc"] = bid[-1].timestamp.isoformat()
        for minutes in (5, 30):
            bars = resample(bid, minutes)
            manifest[f"m{minutes}_rows"] = write_csv(bars, output / f"XAUUSD_BID_M{minutes}.csv")
        manifest["execution_realistic_inputs_available"] = False
        manifest["warning"] = "BID-only data cannot model spread or executable ASK/BID fills."
    output.mkdir(parents=True, exist_ok=True)
    (output / "archive_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Build local XAU/USD BID/ASK M5 and M30 archives from M1 CSVs.")
    parser.add_argument("--bid", "--input", dest="bid", required=True, help="Normalized BID M1 CSV")
    parser.add_argument("--ask", help="Normalized ASK M1 CSV; recommended for spread-aware research")
    parser.add_argument("--output-dir", default="data/historical")
    args = parser.parse_args()
    print(json.dumps(build_archive(args.bid, args.output_dir, args.ask), indent=2))


if __name__ == "__main__":
    main()
