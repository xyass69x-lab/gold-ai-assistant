import unittest

from app.quant_engine import analyze, atr, ema, run_quant_backtest, run_quant_diagnostics


class QuantEngineTests(unittest.TestCase):
    def _bars(self, n=320, step=0.2):
        bars=[]
        p=2300.0
        for i in range(n):
            o=p
            p += step
            bars.append({"timestamp":i*1800,"open":o,"high":p+0.35,
                         "low":o-0.25,"close":p})
        return bars

    def test_indicators_have_expected_shape(self):
        bars=self._bars()
        closes=[b["close"] for b in bars]
        self.assertEqual(len(ema(closes,20)),len(bars))
        self.assertEqual(len(atr(bars)),len(bars))
        self.assertIsNotNone(atr(bars)[-1])

    def test_no_signal_when_market_is_flat(self):
        bars=[{"timestamp":i*1800,"open":2300.0,"high":2300.1,
               "low":2299.9,"close":2300.0} for i in range(320)]
        result=analyze(bars)
        self.assertIsNone(result["side"])

    def test_requires_sufficient_history(self):
        self.assertIsNone(analyze(self._bars(100)))

    def test_backtest_returns_risk_metrics(self):
        result=run_quant_backtest(self._bars(330))
        self.assertIn("profit_factor",result)
        self.assertIn("max_drawdown_r",result)
        self.assertIn("by_side",result)

    def test_diagnostics_reports_thresholds_and_walk_forward(self):
        result=run_quant_diagnostics(self._bars(330))
        self.assertIn("score_ge_78",result["counts"])
        self.assertEqual(set(result["threshold_sweep"]), {"65","70","75","78"})
        self.assertIn("out_sample_trades",result["walk_forward"])


if __name__ == "__main__":
    unittest.main()
