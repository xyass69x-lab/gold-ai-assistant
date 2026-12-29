import unittest
from app.gtc_structure_v2 import POINT_SIZE, STOP_POINTS, TP1_POINTS, TP2_POINTS, format_gtc_signal
from app.gtc_structure_v2_backtest import _simulate
class GTCBacktestCommandTests(unittest.TestCase):
 def test_fixed_settings(self):
  self.assertEqual((POINT_SIZE,STOP_POINTS,TP1_POINTS,TP2_POINTS),(0.10,90,100,150))
 def test_tp2_half_split(self):
  bars=[{"open":2000.0,"high":2016.0,"low":1998.0,"close":2014.0}]
  net,_,outcome,tp1=_simulate(bars,0,"BUY")
  self.assertEqual((net,outcome,tp1),(125.0,"TP2",True))
 def test_stop_first_same_candle(self):
  bars=[{"open":2000.0,"high":2016.0,"low":1990.0,"close":2008.0}]
  net,_,outcome,tp1=_simulate(bars,0,"BUY")
  self.assertEqual((net,outcome,tp1),(-90.0,"SL",False))
 def test_confidence_disclaimer(self):
  msg=format_gtc_signal({"side":"BUY","confidence":90,"timeframe":"H1/M15/M5","entry":2000,"stop_loss":1991,"tp1":2010,"tp2":2015,"reason":"confirmed"})
  self.assertIn("ليست احتمال ربح",msg)
if __name__=="__main__": unittest.main()
