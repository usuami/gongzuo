import os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import main, market_router

class V181Tests(unittest.TestCase):
    def test_user_risk_parameters(self):
        self.assertAlmostEqual(main.RISK_PER_TRADE, 0.04)
        self.assertEqual(main.MAX_LEVERAGE, 20)
        self.assertEqual(main.MAX_OPEN_POSITIONS, 5)
        # v2.0.0-p7：PAPER_MAX_OPEN_POSITIONS 已删除——模拟盘不设仓位上限，
        # 5 仓只是实盘上限（MAX_OPEN_POSITIONS）。

    def test_symbol_normalization(self):
        self.assertEqual(market_router.normalize_symbol('BTC-USDT-SWAP'), 'BTCUSDT')
        self.assertEqual(market_router.normalize_symbol('1000PEPE-USDT-SWAP'), '1000PEPEUSDT')
    def test_dynamic_contract_sizing(self):
        old = market_router.instrument_size_rules
        market_router.instrument_size_rules = lambda s: {'instId':s[:-4]+'-USDT-SWAP','ctVal':0.01,'ctValCcy':s[:-4],'lotSz':1.0,'minSz':1.0,'tickSz':0.0001,'ctMult':1.0}
        try:
            result=main._build_order_preview({'symbol':'PEPEUSDT','side':'LONG','entry':1,'stop':0.98,'tp1':1.02,'tp2':1.04,'equity_usdt':1000})
            self.assertTrue(result['ok'], result)
            self.assertEqual(result['exchange'],'OKX')
            self.assertAlmostEqual(result['quantity'], result['contracts']*0.01)
            self.assertGreaterEqual(result['contracts'], result['min_contracts'])
        finally: market_router.instrument_size_rules=old
    def test_live_order_needs_switches_and_keys(self):
        for k in ('LIVE_TRADING','DRY_RUN','OKX_API_KEY','OKX_API_SECRET','OKX_API_PASSPHRASE'):
            os.environ.pop(k, None)
        result=main.execute_live_order({'symbol':'BTCUSDT'})
        self.assertFalse(result['executed']); self.assertFalse(result['sent_to_exchange'])
        self.assertFalse(main._live_trading_status()['live_trading'])
    def test_dynamic_trend_accepts_arbitrary_market(self):
        old=market_router.routed_candles
        rows=[{'close':100+i*0.1,'source':'OKX'} for i in range(100)]
        market_router.routed_candles=lambda s, interval, limit: rows
        try:
            result=main.fetch_trend(['PEPEUSDT'])
            self.assertTrue(result['ok'], result)
            self.assertIn('PEPEUSDT',result['markets'])
            self.assertIn('BTCUSDT',result['markets'])
        finally: market_router.routed_candles=old

if __name__=='__main__': unittest.main()
