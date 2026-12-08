import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import main, backtest

class V192Tests(unittest.TestCase):
    def test_selected_risk_parameters(self):
        self.assertAlmostEqual(main.RISK_PER_TRADE, 0.04)
        self.assertEqual(main.MAX_LEVERAGE, 20)
        self.assertEqual(main.MAX_OPEN_POSITIONS, 5)
        # v1.9.3 removed the 12% portfolio cap: max simultaneous risk is now
        # 5 positions x 4% = 20% of equity.
        self.assertFalse(hasattr(main, "MAX_PORTFOLIO_RISK"))

    def test_live_is_not_hard_locked_but_still_gated(self):
        # v1.9.3 removed the v1.9.2 live hard lock. Live is an option again,
        # but it still needs switch + keys + DRY_RUN off; with the default
        # test env (switch off, no keys) nothing goes live.
        st = main._live_trading_status()
        self.assertFalse(st["live_trading_hard_locked"])
        self.assertFalse(st["live_trading"])
        result = main.execute_live_order({"symbol": "BTCUSDT"})
        self.assertFalse(result["executed"])
        self.assertFalse(result["sent_to_exchange"])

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
            # v1.9.3+ returns computed "leverage" (capped at 20x by the
            # leverage check above); there is no "leverage_cap" key.
            self.assertGreaterEqual(result['leverage'],1)
            self.assertLessEqual(result['leverage'],20)
        finally:
            main._AI_CAPITAL_USDT=old_cap
            market_router.instrument_size_rules=old

    def test_paper_open_works_by_default_without_backtest_gate(self):
        # v1.9.3 removed the PAPER_BACKTEST_APPROVED / PAPER_AUTO_OPEN_ENABLED
        # gate: webhook signals that pass risk checks open paper positions
        # by default. There is no approval flag left in main.
        import tempfile
        self.assertFalse(hasattr(main, "PAPER_BACKTEST_APPROVED"))
        self.assertFalse(hasattr(main, "PAPER_AUTO_OPEN_ENABLED"))
        old_path=main.PAPER_DB_PATH
        try:
            with tempfile.TemporaryDirectory() as d:
                main.PAPER_DB_PATH=os.path.join(d,'paper.sqlite3')
                rec={'signal_id':'gate-test','symbol':'BTCUSDT','direction':'LONG'}
                result=main._paper_open_from_webhook(rec,{'entry':100,'stop':98,'tp1':102,'tp2':104,'quantity':0.1,'risk_usdt':0.4})
                self.assertTrue(result['opened'],result)
        finally:
            main.PAPER_DB_PATH=old_path

    def test_no_portfolio_cap_five_position_ceiling_only(self):
        # v1.9.3 removed the 12% portfolio cap. Five 4%-risk positions may
        # now open together (max simultaneous risk 20%); only the 5-position
        # ceiling still blocks a 6th symbol.
        # v2.0.0-p7：模拟盘连 5 仓上限也取消了（实盘仍是 5 仓），第 6 个
        # 不同币种的模拟仓也能开；同币重复仍由 _paper_open_from_webhook 拦。
        import tempfile
        old_path=main.PAPER_DB_PATH
        old_capital=main._AI_CAPITAL_USDT
        try:
            with tempfile.TemporaryDirectory() as d:
                main.PAPER_DB_PATH=os.path.join(d,'paper.sqlite3')
                main._AI_CAPITAL_USDT=10.0
                for i,sym in enumerate(("BTCUSDT","ETHUSDT","SOLUSDT","XRPUSDT","DOGEUSDT"),1):
                    rec={"signal_id":f"portfolio-{i}","symbol":sym,"direction":"LONG"}
                    pv={"entry":100,"stop":98,"tp1":102,"tp2":104,"quantity":0.1,"risk_usdt":0.4,"equity_usdt":10}
                    self.assertTrue(main._paper_open_from_webhook(rec,pv)["opened"], sym)
                rec={"signal_id":"portfolio-6","symbol":"ADAUSDT","direction":"LONG"}
                pv={"entry":100,"stop":98,"tp1":102,"tp2":104,"quantity":0.1,"risk_usdt":0.4,"equity_usdt":10}
                self.assertTrue(main._paper_open_from_webhook(rec,pv)["opened"])
        finally:
            main.PAPER_DB_PATH=old_path
            main._AI_CAPITAL_USDT=old_capital

if __name__ == "__main__":
    unittest.main()
