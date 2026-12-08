import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import main, backtest

class V192Tests(unittest.TestCase):
    def test_selected_risk_parameters(self):
        self.assertAlmostEqual(main.RISK_PER_TRADE, 0.04)
        self.assertEqual(main.MAX_LEVERAGE, 20)
        self.assertEqual(main.MAX_OPEN_POSITIONS, 5)
        self.assertAlmostEqual(main.MAX_PORTFOLIO_RISK, 0.12)

    def test_live_is_hard_locked_even_if_env_requests_it(self):
        old = dict(os.environ)
        try:
            os.environ["LIVE_TRADING"] = "true"
            os.environ["DRY_RUN"] = "false"
            os.environ["OKX_API_KEY"] = "dummy"
            os.environ["OKX_API_SECRET"] = "dummy"
            os.environ["OKX_API_PASSPHRASE"] = "dummy"
            self.assertFalse(main._live_trading_status()["live_trading"])
            self.assertTrue(main._live_trading_status()["live_trading_hard_locked"])
            result = main.execute_live_order({"symbol":"BTCUSDT"})
            self.assertFalse(result["executed"])
            self.assertFalse(result["sent_to_exchange"])
        finally:
            os.environ.clear(); os.environ.update(old)

    def test_backtest_rejects_insufficient_history(self):
        self.assertFalse(backtest.run_backtest("BTCUSDT", [], [], 10)["ok"])

    def test_backtest_returns_metrics_without_lookahead_crash(self):
        h1=[]; h4=[]
        for i in range(120):
            c=100 + i*0.15 + (2 if (i//18)%2 else -2)
            h1.append({"time":i*3600000,"open":c-0.1,"high":c+0.5,"low":c-0.5,"close":c})
        for i in range(80):
            c=100 + i*0.5
            h4.append({"time":i*14400000,"open":c-0.1,"high":c+0.7,"low":c-0.7,"close":c})
        r=backtest.run_backtest("BTCUSDT",h1,h4,10)
        self.assertTrue(r["ok"],r)
        self.assertIn("profit_factor",r)
        self.assertIn("approved_for_paper_auto_open",r)

    def test_order_preview_uses_four_percent_risk_and_20x_cap(self):
        import market_router
        old=market_router.instrument_size_rules
        old_cap=main._AI_CAPITAL_USDT
        market_router.instrument_size_rules=lambda s: {'instId':s[:-4]+'-USDT-SWAP','ctVal':0.01,'ctValCcy':s[:-4],'baseCcy':s[:-4],'lotSz':1.0,'minSz':1.0,'tickSz':0.0001,'ctMult':1.0}
        try:
            main._AI_CAPITAL_USDT=10.0
            result=main._build_order_preview({'symbol':'TESTUSDT','side':'LONG','entry':100,'stop':98,'tp1':102,'tp2':104,'equity_usdt':10})
            self.assertTrue(result['ok'],result)
            self.assertAlmostEqual(result['risk_usdt'],0.4,places=6)
            self.assertEqual(result['leverage_cap'],20)
        finally:
            main._AI_CAPITAL_USDT=old_cap
            market_router.instrument_size_rules=old

    def test_paper_open_requires_backtest_approval_and_auto_enable(self):
        import tempfile
        old_path=main.PAPER_DB_PATH
        old_approved=main.PAPER_BACKTEST_APPROVED
        old_enabled=main.PAPER_AUTO_OPEN_ENABLED
        try:
            with tempfile.TemporaryDirectory() as d:
                main.PAPER_DB_PATH=os.path.join(d,'paper.sqlite3')
                main.PAPER_BACKTEST_APPROVED=False
                main.PAPER_AUTO_OPEN_ENABLED=False
                rec={'signal_id':'gate-test','symbol':'BTCUSDT','direction':'LONG'}
                result=main._paper_open_from_webhook(rec,{'entry':100,'stop':98,'tp1':102,'tp2':104,'quantity':0.1,'risk_usdt':0.4})
                self.assertFalse(result['opened'])
                self.assertIn('回测',result['reason'])
        finally:
            main.PAPER_DB_PATH=old_path
            main.PAPER_BACKTEST_APPROVED=old_approved
            main.PAPER_AUTO_OPEN_ENABLED=old_enabled

    def test_portfolio_risk_cap_and_five_position_ceiling(self):
        import tempfile
        old_path=main.PAPER_DB_PATH
        old_approved=main.PAPER_BACKTEST_APPROVED
        old_enabled=main.PAPER_AUTO_OPEN_ENABLED
        old_capital=main._AI_CAPITAL_USDT
        try:
            with tempfile.TemporaryDirectory() as d:
                main.PAPER_DB_PATH=os.path.join(d,'paper.sqlite3')
                main.PAPER_BACKTEST_APPROVED=True
                main.PAPER_AUTO_OPEN_ENABLED=True
                main._AI_CAPITAL_USDT=10.0
                for i,sym in enumerate(("BTCUSDT","ETHUSDT","SOLUSDT"),1):
                    rec={"signal_id":f"portfolio-{i}","symbol":sym,"direction":"LONG"}
                    pv={"entry":100,"stop":98,"tp1":102,"tp2":104,"quantity":0.1,"risk_usdt":0.4,"equity_usdt":10}
                    self.assertTrue(main._paper_open_from_webhook(rec,pv)["opened"])
                rec={"signal_id":"portfolio-4","symbol":"XRPUSDT","direction":"SHORT"}
                pv={"entry":100,"stop":102,"tp1":98,"tp2":96,"quantity":0.1,"risk_usdt":0.4,"equity_usdt":10}
                result=main._paper_open_from_webhook(rec,pv)
                self.assertFalse(result["opened"])
                self.assertIn("组合风险预算超限",result["reason"])
        finally:
            main.PAPER_DB_PATH=old_path
            main.PAPER_BACKTEST_APPROVED=old_approved
            main.PAPER_AUTO_OPEN_ENABLED=old_enabled
            main._AI_CAPITAL_USDT=old_capital

if __name__ == "__main__":
    unittest.main()
