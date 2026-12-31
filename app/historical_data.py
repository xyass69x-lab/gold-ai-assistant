"""Local OHLC archive utilities for reproducible XAU/USD backtests.

Input CSV must contain timestamp, open, high, low, close; volume is optional.
Timestamps are normalized to UTC. This module does not fetch data or alter
live trading code: provider downloads are intentionally kept separate.
"""
from __future__ import annotations

import argparse
import csv
import json
from dataclasses import asdict, dataclass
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
        # Unix seconds or milliseconds.
        number = float(value)
        if number > 10_000_000_000:
            number /= 1000.0
        return datetime.fromtimestamp(number, tz=timezone.utc)
    except ValueError:
        pass
    normalized = value.replace("Z", "+00:00")
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        # Naive provider timestamps must be explicitly documented as UTC.
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def load_csv(path: str | Path) -> list[Candle]:
    """Load normalized OHLC CSV; column names are case-insensitive."""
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
                    timestamp=parse_timestamp(row[fields["timestamp"]]),
                    open=float(row[fields["open"]]),
                    high=float(row[fields["high"]]),
                    low=float(row[fields["low"]]),
                    close=float(row[fields["close"]]),
                    volume=float(row[fields["volume"]]) if "volume" in fields and row[fields["volume"]] else 0.0,
                )
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid row {line_no}: {exc}") from exc
            if candle.high < max(candle.open, candle.close, candle.low):
                raise ValueError(f"invalid OHLC high at row {line_no}")
            if candle.low > min(candle.open, candle.close, candle.high):
                raise ValueError(f"invalid OHLC low at row {line_no}")
            rows.append(candle)
    rows.sort(key=lambda item: item.timestamp)
    deduped: dict[datetime, Candle] = {}
    for candle in rows:
        deduped[candle.timestamp] = candle
    return list(deduped.values())


def resample(candles: Iterable[Candle], minutes: int) -> list[Candle]:
    """Aggregate smaller candles into UTC-aligned bars; discard incomplete bars."""
    if minutes not in (5, 30):
        raise ValueError("only M5 and M30 are supported")
    source = sorted(candles, key=lambda item: item.timestamp)
    if not source:
        return []
    seconds = minutes * 60
    buckets: dict[int, list[Candle]] = {}
    for candle in source:
        epoch = int(candle.timestamp.timestamp())
        bucket = epoch - (epoch % seconds)
        buckets.setdefault(bucket, []).append(candle)

    output: list[Candle] = []
    for bucket, group in sorted(buckets.items()):
        # Require every minute in the target bar; missing minutes invalidate it.
        expected = minutes
        minute_keys = {int(item.timestamp.timestamp()) // 60 for item in group}
        start_minute = bucket // 60
        if len(minute_keys) != expected or any(start_minute + i not in minute_keys for i in range(expected)):
            continue
        output.append(Candle(
            timestamp=datetime.fromtimestamp(bucket, tz=timezone.utc),
            open=group[0].open,
            high=max(item.high for item in group),
            low=min(item.low for item in group),
            close=group[-1].close,
            volume=sum(item.volume for item in group),
        ))
    return output


def write_csv(candles: Iterable[Candle], path: str | Path) -> int:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with destination.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        for candle in candles:
            writer.writerow([
                candle.timestamp.isoformat().replace("+00:00", "Z"),
                candle.open, candle.high, candle.low, candle.close, candle.volume,
            ])
            count += 1
    return count


def build_archive(source: str | Path, output_dir: str | Path) -> dict:
    m1 = load_csv(source)
    output = Path(output_dir)
    stats = {"source": str(source), "m1_rows": len(m1), "m5_rows": 0, "m30_rows": 0}
    for minutes in (5, 30):
        bars = resample(m1, minutes)
        stats[f"m{minutes}_rows"] = write_csv(bars, output / f"XAUUSD_M{minutes}.csv")
    if m1:
        stats["first_utc"] = m1[0].timestamp.isoformat()
        stats["last_utc"] = m1[-1].timestamp.isoformat()
    (output / "archive_manifest.json").write_text(json.dumps(stats, indent=2), encoding="utf-8")
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Build local XAU/USD M5 and M30 CSV archives from M1 CSV.")
    parser.add_argument("--input", required=True, help="Normalized M1 CSV input")
    parser.add_argument("--output-dir", default="data/historical")
    args = parser.parse_args()
    print(json.dumps(build_archive(args.input, args.output_dir), indent=2))


if __name__ == "__main__":
    main()
