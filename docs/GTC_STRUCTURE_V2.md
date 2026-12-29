# GTC Structure v2 — Research specification

## Signal model
- H1: EMA20/EMA50 alignment and directional slope define the market regime.
- M15: confirmed swing structure must show higher highs/higher lows for BUY or lower highs/lower lows for SELL.
- M5: the fully closed confirmation candle must sweep the prior 12-bar liquidity extreme, close beyond the prior 3-bar micro-structure level, and show directional displacement of at least 1.20 times the recent average candle range.
- Optional evidence for the confidence score: three-candle FVG and a close in the outer 25% of the candle range.
- Entry: next M5 candle open. No intrabar or forming-candle signal is allowed.

## Fixed trade levels
The project’s previously used fixed-point convention is retained: one gold point is 0.10 XAU/USD price units.
- Stop loss: 90 points (9.00 price units).
- TP1: 100 points (10.00 price units).
- TP2: 150 points (15.00 price units).
- Position allocation: 50% at TP1 and 50% at TP2.
- The stop remains at its original level; it is not moved after TP1.
- Maximum holding period in the research simulation: 24 M5 candles. Any remainder is closed at the final candle close.

## Confidence
Confidence is an evidence score calculated after the M5 confirmation candle closes. It is not a calibrated probability of profit and must not be presented as one.

## Backtest rules
- The endpoint `/api/gtc/backtest` fetches the repository's historical OHLC dataset and runs GTC v2 only.
- A minimum of 3000 closed M5 bars is required before the backtest will report results. The first 70% of the chronological sample is TRAIN; the final 30% is OUT-OF-SAMPLE.
- Entries are at the next M5 open after confirmation.
- If a stop and target are both touched in the same OHLC candle, the stop is counted first.
- Only one GTC trade is held at a time; new entries are skipped until the prior trade exits.
- Spread, slippage, commission and news effects are not included in the base run. A configurable cost in points can be supplied to the endpoint.
- This is a research implementation and is not enabled on the production/main branch by this change.


The isolated GitHub Actions workflow `.github/workflows/gtc-v2-backtest.yml` runs unit tests and the full historical backtest on research-branch updates. It uploads the JSON report as a workflow artifact.
