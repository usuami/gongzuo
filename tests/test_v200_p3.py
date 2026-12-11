"""v2.0 阶段 3：回测测试（全部离线，合成数据）。"""
import os, random, sys, threading, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import backtest_v2 as bt
import market_router
import risk_engine

H1 = bt.H1
T0 = 1_750_000_000_000 // bt.H8 * bt.H8


def series(n, seed, drift=0.001):
    rnd, px, h1 = random.Random(seed), 100.0, []
    for i in range(n):
        d = drift if (i // 250) % 2 == 0 else -drift
        c = px * (1 + d + rnd.gauss(0, 0.006))
        h1.append({"time": T0 + i * H1, "open": px, "high": max(px, c) * 1.002,
                   "low": min(px, c) * 0.998, "close": c, "volume": 100 + rnd.random() * 100})
        px = c
    h4 = [{"time": g[0]["time"], "open": g[0]["open"], "high": max(x["high"] for x in g),
           "low": min(x["low"] for x in g), "close": g[-1]["close"], "volume": sum(x["volume"] for x in g)}
          for g in (h1[i:i + 4] for i in range(0, n - n % 4, 4))]
    return {"h1": h1, "h4": h4, "funding": [], "rules": None, "trade": True}


def flat(bars):
    h1 = [{"time": T0 + i * H1, "open": o, "high": h, "low": l, "close": c, "volume": 1}
          for i, (o, h, l, c) in enumerate(bars)]
    return {"BTCUSDT": {"h1": h1, "h4": [], "funding": [], "rules": None}}


def one(bars, side="LONG", score=85, live=False):
    data = flat(bars)
    sig = {T0 + H1: [{"symbol": "BTCUSDT", "direction": side, "score": score, "atr": 1.0}]}
    return bt.simulate(data, sig, T0, T0 + len(bars) * H1, 1000.0, 60, live)


class BacktestTests(unittest.TestCase):
    def test_constants_match_main_rules(self):
        src = open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "main.py"), encoding="utf-8").read()
        for text in ("MAX_LEVERAGE = 20 ", "RISK_PER_TRADE = 0.04 ", "MAX_OPEN_POSITIONS = 5 "):
            self.assertIn(text, src)
        self.assertEqual((bt.MAX_LEVERAGE, bt.BASE_RISK, bt.MAX_POSITIONS), (20, 0.04, 5))

    def test_stop_loss_costs_stay_near_budget(self):
        # v2.0.0-p7：one() 默认评分 85，模拟盘按目标杠杆 20x 开仓；止损
        # 距离 2%，一笔止损约亏 20x × 2% × 1000 = 400 USDT（含费用约 424）。
        # v2.0.0-p20：低于 70 分的信号也全部 20x，止损亏损与高分信号同档
        # （回测纸面口径不建模可用保证金上限，名义直接 20x × 权益）。
        r = one([(100, 100, 100, 100), (100, 100.5, 97, 97.5)])
        self.assertEqual(r["exit_reasons"], {"STOP_LOSS": 1})
        self.assertTrue(400 < -r["net_pnl_usdt"] <= 450, r)
        self.assertGreater(r["costs_usdt"]["fees"], 0)
        self.assertGreater(r["costs_usdt"]["slippage"], 0)
        low = one([(100, 100, 100, 100), (100, 100.5, 97, 97.5)], score=60)
        self.assertEqual(low["exit_reasons"], {"STOP_LOSS": 1})
        self.assertTrue(400 < -low["net_pnl_usdt"] <= 450, low)

    def test_stop_wins_when_both_touched_and_gap_is_worse(self):
        self.assertEqual(one([(100,) * 4, (100, 110, 97, 105)])["exit_reasons"], {"STOP_LOSS": 1})
        gap = one([(100,) * 4, (100, 100.5, 99.5, 100), (90, 91, 89, 90)])
        self.assertLess(gap["net_pnl_usdt"], -150)

    def test_live_rules_cap_loss_but_paper_p7_does_not(self):
        bars = [(100, 100, 100, 100), (100, 100.5, 97, 97.5)]
        paper, live = one(bars), one(bars, live=True)
        self.assertGreater(-paper["net_pnl_usdt"], 100)   # 20x 目标杠杆：亏远超 4%
        self.assertLessEqual(-live["net_pnl_usdt"], 40)    # 4% 风险预算

    def test_take_profit_and_short(self):
        r = one([(100,) * 4, (100, 107, 99.5, 106)])
        self.assertEqual(r["exit_reasons"], {"TP2_FINAL_CLOSE": 1})
        self.assertGreater(r["net_pnl_usdt"], 0)
        s = one([(100,) * 4, (100, 100.5, 93, 94)], side="SHORT")
        self.assertGreater(s["net_pnl_usdt"], 0)

    def test_funding_charged_and_assumption_counted(self):
        bars = [(100, 100.1, 99.9, 100)] * 12
        r = one(bars)
        self.assertEqual((r["funding_charges"], r["funding_assumed"]), (1, 1))
        self.assertGreater(r["costs_usdt"]["funding"], 0)

    def test_no_lookahead(self):
        data = {"BTCUSDT": series(700, 1)}
        full = bt.build_signals(data)
        cut = T0 + 500 * H1
        d = data["BTCUSDT"]
        past = {"BTCUSDT": {**d, "h1": [x for x in d["h1"] if x["time"] + H1 <= cut],
                            "h4": [x for x in d["h4"] if x["time"] + bt.H4 <= cut]}}
        self.assertTrue(full)
        self.assertEqual({t: v for t, v in full.items() if t <= cut}, bt.build_signals(past))

    def test_sizing_matches_paper_trading(self):
        import main
        rules = {"instId": "X", "ctVal": 0.1, "ctValCcy": "ETH", "baseCcy": "ETH", "lotSz": 0.01,
                 "minSz": 0.01, "tickSz": 0.01, "ctMult": 1}
        with mock.patch.object(market_router, "instrument_size_rules", return_value=rules), \
             mock.patch.object(main, "_AI_CAPITAL_USDT", 15.0):
            pv = main._build_order_preview({"symbol": "ETHUSDT", "side": "LONG", "entry": 4000, "stop": 3920,
                                            "tp1": 4080, "tp2": 4160, "equity_usdt": 15},
                                           risk_usdt=0.3, cost_rate=risk_engine.cost_rate())
        qty, half = bt.size_position(4000, 3920, 15, 0.3, 300, rules)
        self.assertAlmostEqual(qty, pv["quantity"])
        self.assertAlmostEqual(half, pv["tp1_quantity"])

    def test_walk_forward_report(self):
        data = {"BTCUSDT": series(2000, 1), "AAAUSDT": series(2000, 2)}
        r = bt.run(data, 1000.0)
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(r["grid_in_sample"]), 9)
        c = r["current_params"]
        self.assertLess(c["in_sample"]["to"], c["out_of_sample"]["to"])
        self.assertIn(c["verdict"]["result"], ("通过", "未通过", "样本不足"))

    def test_override_does_not_leak_to_other_threads(self):
        seen = []
        with risk_engine.override(atr_stop_mult=9):
            t = threading.Thread(target=lambda: seen.append(risk_engine.config()["atr_stop_mult"]))
            t.start(); t.join()
        self.assertEqual(seen, [2.0])
        self.assertEqual(risk_engine.config()["atr_stop_mult"], 2.0)

    def test_history_pagination(self):
        def fake(url, params=None):
            after = int(params.get("after", 1000))
            return {"code": "0", "data": [[str(t), "1", "1", "1", "1", "1", "1", "1", "1"]
                                          for t in range(after - 1, max(after - 301, 0), -1)]}
        with mock.patch.object(market_router, "_get", side_effect=fake), \
             mock.patch.object(market_router, "get_instrument", return_value={"instId": "X"}):
            rows = market_router.get_history_candles("XUSDT", "1h", 100, pause=0)
        self.assertEqual((rows[0]["time"], rows[-1]["time"], len(rows)), (100, 999, 900))


class EndpointTests(unittest.TestCase):
    def test_requires_token_and_saves_report(self):
        import main, tempfile, time
        os.environ.pop("NEXUS_ADMIN_TOKEN", None)
        self.assertEqual(main.backtest_run({}, None).status_code, 503)
        with mock.patch.dict(os.environ, {"NEXUS_ADMIN_TOKEN": "t"}), tempfile.TemporaryDirectory() as d, \
             mock.patch.object(main, "PAPER_DB_PATH", os.path.join(d, "x.db")), \
             mock.patch.object(bt, "run_live", return_value={"ok": True, "marker": 7}):
            self.assertEqual(main.backtest_run({}, "bad").status_code, 401)
            self.assertEqual(main.backtest_run({"days": 9999}, "t").status_code, 400)
            self.assertTrue(main.backtest_run({}, "t")["started"])
            for _ in range(100):
                if not main._BACKTEST["running"]:
                    break
                time.sleep(0.02)
            main._BACKTEST.pop("report", None)  # 模拟重启后从库里读
            self.assertEqual(main.backtest_report()["report"]["marker"], 7)


if __name__ == "__main__":
    unittest.main()
