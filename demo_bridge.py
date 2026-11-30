"""Read-only demo MT5 probe. Run on Windows with MetaTrader5 installed and terminal logged in."""
import json
import MetaTrader5 as mt5

def probe():
    if not mt5.initialize():
        raise RuntimeError(str(mt5.last_error()))
    try:
        account = mt5.account_info()
        if account is None or account.trade_mode != mt5.ACCOUNT_TRADE_MODE_DEMO:
            raise RuntimeError("Demo account required")
        symbol = "XAUUSD"
        if not mt5.symbol_select(symbol, True):
            raise RuntimeError("Gold symbol unavailable; check broker symbol")
        info = mt5.symbol_info(symbol)
        tick = mt5.symbol_info_tick(symbol)
        if info is None or tick is None:
            raise RuntimeError("No gold quote")
        return {"demo": True, "symbol": symbol, "bid": tick.bid, "ask": tick.ask,
                "spread_price": tick.ask - tick.bid, "volume_min": info.volume_min,
                "volume_step": info.volume_step, "stops_level": info.trade_stops_level,
                "point": info.point, "orders_enabled": False}
    finally:
        mt5.shutdown()

if __name__ == "__main__":
    print(json.dumps(probe(), ensure_ascii=False))
