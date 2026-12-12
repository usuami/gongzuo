"""v2.0.0-p33: P1 hygiene cleanup only (no trading-logic change).

- Dead Binance/Kraken-era constants and tables removed from main.py
  (BINANCE_KLINES_URL, BINANCE_VISION_KLINES_URL, KRAKEN_OHLC_URL,
  BINANCE_FAPI_BASE, BINANCE_VIP0_TAKER_RATE, LIVE_ALLOWLIST,
  MIN_NOTIONAL_BY_SYMBOL, MIN_NOTIONAL_USDT); none were referenced.
- Orphan worker.py / fee_engine.py deleted from the repo; nothing imports them.
- Settings persistence audited: every settings-file key is DB-backed and
  loaded at startup (ai_capital, trade_mode, trade_mode_prev, entries_halted;
  live_enabled is a mirror of trade_mode). The JSON file is fallback only.
"""
import os, unittest

ROOT = os.path.dirname(os.path.dirname(__file__))
MAIN = open(os.path.join(ROOT, "main.py"), encoding="utf-8").read()


class TestP33Hygiene(unittest.TestCase):
    def test_version(self):
        self.assertIn('VERSION = "2.0.0-p33"', MAIN)

    def test_dead_constants_gone(self):
        for name in ("BINANCE_KLINES_URL", "BINANCE_VISION_KLINES_URL",
                     "KRAKEN_OHLC_URL", "BINANCE_FAPI_BASE",
                     "BINANCE_VIP0_TAKER_RATE", "LIVE_ALLOWLIST",
                     "MIN_NOTIONAL_BY_SYMBOL", "MIN_NOTIONAL_USDT",
                     "binance_side"):
            self.assertNotIn(name, MAIN)

    def test_orphans_not_imported(self):
        self.assertNotIn("import worker", MAIN)
        self.assertNotIn("import fee_engine", MAIN)
        self.assertNotIn("from worker", MAIN)
        self.assertNotIn("from fee_engine", MAIN)

    def test_settings_keys_db_backed(self):
        for row in ("__ai_capital__", "__trade_mode__",
                    "__trade_mode_prev__", "__halt__"):
            self.assertIn(row, MAIN)
        for loader in ("_load_ai_capital()", "_load_trade_mode()",
                       "_load_halt()"):
            self.assertIn(loader, MAIN)


if __name__ == "__main__":
    unittest.main()
