# Historical XAU/USD data pipeline

This is an isolated preparation tool for backtest datasets. It does not change
live signal generation, order execution, Telegram notifications, or either
strategy's rules.

## Data source and licensing

Dukascopy is a candidate source for historical XAU/USD data. Confirm the
instrument mapping, timestamps, coverage, data rights, and download format
before importing it. The pipeline deliberately accepts a normalized CSV rather
than assuming that every provider's raw archive has the same binary format.

Required input columns:

```csv
timestamp,open,high,low,close,volume
2026-01-01T00:00:00Z,....,....,....,....,....
```

Timestamps should represent the start time of each M1 candle in UTC. If a
provider supplies broker-local timestamps, convert them to UTC before import.
Do not mix XAU/USD feeds from different providers in one archive.

## Build M5 and M30

From the repository root:

```bash
python -m app.historical_data --input data/incoming/XAUUSD_M1.csv --output-dir data/historical
```

The command creates:
- `XAUUSD_M5.csv`
- `XAUUSD_M30.csv`
- `archive_manifest.json`

Only complete bars are emitted. M5 requires all five source minutes and M30
requires all thirty. Duplicate timestamps are resolved by keeping the last row.
Invalid OHLC rows fail the import instead of being silently repaired.

## Validation before backtesting

1. Confirm symbol and provider identity (XAU/USD spot is not identical to every
   broker's XAUUSD CFD).
2. Confirm UTC timestamps and session boundaries.
3. Compare sampled candles against the intended execution broker.
4. Measure missing minutes and rejected/incomplete bars.
5. Include bid/ask spread, commissions, and slippage in the backtest model.
6. Keep M5 and M30 reports separate and preserve the exact strategy parameters.

## Storage

Keep raw provider files and normalized archives outside Git. Do not commit
market data, API keys, or account credentials. A persistent disk is required
if archives are later stored on Render; ephemeral service storage is not a
durable archive.

## Current scope

This commit only provides CSV normalization, M5/M30 resampling, a manifest, and
unit tests. It does not automatically download Dukascopy data, connect the
pipeline to existing backtest engines, or deploy anything. Those steps require
a verified provider export and a separate integration review.
