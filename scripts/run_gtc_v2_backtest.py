from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.historical_data import fetch_historical_market_data
from app.gtc_structure_v2_backtest import run_gtc_backtest


if __name__ == "__main__":
    cost_points = float(os.getenv("GTC_BACKTEST_COST_POINTS", "0"))
    dataset = fetch_historical_market_data()
    report = run_gtc_backtest(dataset, cost_points=cost_points)
    print(json.dumps(report, ensure_ascii=False, indent=2))
