# Historical XAU/USD data pipeline

This isolated tool prepares local historical archives for research/backtests. It
does not change live signal generation, order execution, Telegram notifications,
Render configuration, or either strategy's rules. Work remains on the
`feature/historical-gold-data-pipeline` branch until separately reviewed.

## Input format

Provide normalized M1 CSV files with headers:

```csv
timestamp,open,high,low,close,volume
2026-01-01T00:00:00Z,....,....,....,....,....
```

Timestamps are candle-start times in UTC. Unix seconds, Unix milliseconds,
and ISO-8601 timestamps are accepted. Naive ISO timestamps are interpreted as
UTC. OHLC values must be finite and internally valid; negative volume is
rejected. Duplicate timestamps keep the last row.

## Build separate BID and ASK archives

Download BID and ASK independently from the same provider, instrument, date
range, and timeframe. Do not combine price sides or providers.

```bash
python -m app.historical_data --bid data/incoming/XAUUSD_BID_M1.csv --ask data/incoming/XAUUSD_ASK_M1.csv --output-dir data/historical
```

Outputs:
- `XAUUSD_BID_M1.csv`, `XAUUSD_ASK_M1.csv`
- `XAUUSD_BID_M5.csv`, `XAUUSD_ASK_M5.csv`
- `XAUUSD_BID_M30.csv`, `XAUUSD_ASK_M30.csv`
- `archive_manifest.json`

The builder fails closed if BID/ASK timestamps do not match exactly or if ASK
open/close is below BID. The manifest records aligned row counts and close
spread min/max/mean. M5/M30 bars are emitted only when every source minute is
present. BID and ASK are resampled independently; spread is not inferred by
subtracting aggregated candle extrema.

BID-only mode remains available for rough chart research:

```bash
python -m app.historical_data --bid data/incoming/XAUUSD_BID_M1.csv --output-dir data/historical
```

The manifest explicitly marks BID-only archives as unsuitable for spread-aware
execution simulation.

## Dukascopy download example

The external `dukascopy-node` utility can export XAU/USD M1 CSV. Example
commands (check the installed tool's current CLI help before use):

```bash
npx dukascopy-node -i xauusd -from 2026-01-01 -to 2026-01-03 -t m1 -f csv -p bid
npx dukascopy-node -i xauusd -from 2026-01-01 -to 2026-01-03 -t m1 -f csv -p ask
```

Provider rate limits can occur; use a small sample first, cache downloads,
and retry conservatively. A successful archive avoids re-downloading the same
history for each backtest, but initial acquisition is not guaranteed unlimited.

## Validation and caveats

1. Confirm provider instrument, UTC candle-start semantics, and date coverage.
2. Verify BID/ASK timestamps align and inspect manifest spread diagnostics.
3. Compare sampled candles and spreads with the intended broker (Exness).
4. XAU/USD spot data is not automatically identical to an Exness XAUUSD CFD.
5. A full execution model still needs strategy-specific fill rules, commissions,
   slippage, gaps, and order-side handling. This pipeline only prepares data.
6. Keep raw and normalized market data outside Git; do not commit credentials.
7. Keep M5 and M30 tests separate and preserve exact strategy parameters.

## Scope

This change only expands local CSV validation and BID/ASK archive preparation.
It does not automatically download data, connect to live/backtest engines,
change strategy rules, or deploy to Render.
