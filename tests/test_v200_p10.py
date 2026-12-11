"""v2.0.0-p10：浮盈保护阶梯增强（按最高浮盈触发、1m 影线、参数化、回测一致）。全部离线。"""
import json, os, sys, time, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
import backtest_v2 as bt
import market_router
import risk_engine as risk
import review_engine
from test_v200_p3 import one, series
from test_v200_p9 import PaperLadderTests as P9
from test_v200_p1_webhook import main


class LadderPureTests(unittest.TestCase):
    def test_best_price_triggers_even_if_price_fell_back(self):
        # 影线冲到 +1.2（f=0.6）又回到 100.2：只看现价会漏掉保本这一档
        self.assertEqual(risk.ladder_stop("LONG", 100, 98, 100.2, 2.0), (98, None))
        stop, rung = risk.ladder_stop("LONG", 100, 98, 100.2, 2.0, best=101.2)
        self.assertEqual(rung, 0.5)
        self.assertGreater(stop, 100)
        stop, rung = risk.ladder_stop("SHORT", 100, 102, 99.8, 2.0, best=98.7)
        self.assertEqual(rung, 0.5)
        self.assertLess(stop, 100)

    def test_best_never_hurts_when_worse_than_price(self):
        self.assertEqual(risk.ladder_stop("LONG", 100, 98, 102, 2.0, best=100.0), (101, 1.0))

    def test_rungs_are_configurable_and_can_be_switched_off(self):
        with risk.override(ladder_be_r=1.0):
            self.assertEqual(risk.ladder_stop("LONG", 100, 98, 101.2, 2.0), (98, None))  # 0.6R 不再保本
        with risk.override(ladder_lock_profit_r=0.3):
            self.assertAlmostEqual(risk.ladder_stop("LONG", 100, 98, 102, 2.0)[0], 100.6)
        with risk.override(ladder_on=0.0):
            self.assertEqual(risk.ladder_stop("LONG", 100, 98, 105, 2.0, best=106), (98, None))

    def test_lock_level_is_clamped_below_trigger(self):
        # 锁盈位配得比触发位还高会一触发就被打掉：夹到触发位的 90%
        with risk.override(ladder_lock_profit_r=2.0):
            self.assertAlmostEqual(risk.ladder_stop("LONG", 100, 98, 102, 2.0)[0], 100 + 0.9 * 1.0 * 2.0)

    def test_env_garbage_falls_back_to_defaults(self):
        with mock.patch.dict(os.environ, {"LADDER_BE_R": "abc", "LADDER_LOCK_R": "99", "LADDER_ON": "nan"}):
            c = risk.config()
        self.assertEqual((c["ladder_be_r"], c["ladder_lock_r"], c["ladder_on"]), (0.5, 1.0, 1.0))


class WickEngineTests(unittest.TestCase):
    setUp, tearDown = P9.setUp, P9.tearDown
    _payload, _events = P9._payload, P9._events
    _pos, _preview, _stop_moved, _open_legacy = P9._pos, P9._preview, P9._stop_moved, P9._open_legacy

    def _bars(self, *hl):
        base = int(time.time() * 1000) // 60000 * 60000 + 60000
        return [{"time": base + i * 60000, "open": 100.0, "high": h, "low": l, "close": 100.0, "volume": 1}
                for i, (h, l) in enumerate(hl)]

    def _tick(self, price, bars=None, raises=False):
        real = market_router.cached_candles
        def fake(sym, itv, lim=100, ttl=45):
            if itv == "1m":
                if raises:
                    raise RuntimeError("down")
                return bars or []
            return real(sym, itv, lim, ttl)
        t = {"AAAUSDT": {"last": str(price)}}
        with mock.patch.object(market_router, "get_tickers", return_value=t), \
                mock.patch.object(market_router, "cached_candles", side_effect=fake):
            return main._paper_engine_cycle()

    def _exits(self):
        with main._paper_connect() as conn:
            return [(r["event"], json.loads(r["detail_json"])["exit_price"]) for r in conn.execute(
                "SELECT event, detail_json FROM paper_events WHERE event IN "
                "('TP1_HALF_CLOSE','TP2_FINAL_CLOSE','STOP_LOSS','TRAILING_STOP') ORDER BY rowid").fetchall()]

    def test_wick_through_stop_between_polls_closes_at_stop(self):
        self._open_legacy("w1", entry=100.0, stop=98.0, tp1=103.0, tp2=106.0, qty=10.0)
        self._tick(100.5, self._bars((100.8, 97.5)))  # 最新价没事，但影线扫过止损
        self.assertEqual(self._pos()["status"], "CLOSED")
        self.assertEqual(self._exits(), [("STOP_LOSS", 98.0)])
        self.assertAlmostEqual(self._pos()["realized_pnl"], -20.0)

    def test_short_wick_through_stop(self):
        self._open_legacy("w2", side="SHORT", entry=100.0, stop=102.0, tp1=97.0, tp2=94.0, qty=10.0)
        self._tick(99.5, self._bars((102.4, 99.2)))
        self.assertEqual(self._pos()["status"], "CLOSED")
        self.assertEqual(self._exits(), [("STOP_LOSS", 102.0)])

    def test_wick_high_triggers_ladder_and_updates_mfe(self):
        self._open_legacy("w3", entry=100.0, stop=98.0, tp1=103.0, tp2=106.0, qty=10.0)
        self._tick(100.2, self._bars((101.2, 100.0)))  # 影线到 0.6R 又回落
        p = self._pos()
        self.assertEqual(p["status"], "OPEN")
        self.assertGreater(p["stop"], 100.0)  # 已保本
        self.assertEqual([d["ladder_r"] for d in self._stop_moved("w3")], [0.5])
        pv = self._preview()
        self.assertEqual(pv["seen_high"], 101.2)  # 复盘的最大浮盈包含影线
        self.assertEqual(pv["ladder_level"], 0.5)
        # 价格回到保本价下方：保护性出场，记 TRAILING_STOP，不是 STOP_LOSS
        self._tick(100.0, self._bars((100.1, 99.9)))
        self.assertEqual(self._pos()["status"], "CLOSED")
        self.assertEqual(self._exits()[0][0], "TRAILING_STOP")

    def test_wick_reaching_tp1_fills_tp1(self):
        self._open_legacy("w4", entry=100.0, stop=98.0, tp1=102.0, tp2=106.0, qty=10.0)
        self._tick(101.0, self._bars((102.3, 100.9)))
        self.assertEqual(self._pos()["tp1_done"], 1)
        self.assertEqual(self._exits(), [("TP1_HALF_CLOSE", 102.0)])

    def test_stop_has_priority_when_wick_touches_both(self):
        self._open_legacy("w5", entry=100.0, stop=98.0, tp1=102.0, tp2=106.0, qty=10.0)
        self._tick(100.0, self._bars((102.5, 97.5)))  # 顺序未知：保守按止损优先
        self.assertEqual(self._exits(), [("STOP_LOSS", 98.0)])

    def test_each_minute_bar_is_used_once(self):
        self._open_legacy("w6", entry=100.0, stop=98.0, tp1=103.0, tp2=106.0, qty=10.0)
        bars = self._bars((100.5, 99.5))
        self._tick(100.0, bars)
        since = self._preview()["wick_since"]
        self.assertEqual(since, bars[-1]["time"] + 60000)
        # 同一批 K 线第二次调用：起点已经推进，不会重复计入
        with mock.patch.object(market_router, "cached_candles", return_value=bars):
            self.assertEqual(main._wick_range("AAAUSDT", self._pos()["opened_at"], {"wick_since": since}), (None, None))

    def test_entry_minute_is_excluded(self):
        pv = {}
        opened = main._now_iso()
        now_min = int(time.time() * 1000) // 60000 * 60000
        old = [{"time": now_min, "high": 999.0, "low": 1.0}]  # 开仓那一分钟：入场价之前的行情，不能算
        with mock.patch.object(market_router, "cached_candles", return_value=old):
            self.assertEqual(main._wick_range("AAAUSDT", opened, pv), (None, None))

    def test_falls_back_to_price_only_when_candles_fail(self):
        self._open_legacy("w7", entry=100.0, stop=98.0, tp1=103.0, tp2=106.0, qty=10.0)
        self._tick(100.5, raises=True)
        self.assertEqual(self._pos()["status"], "OPEN")  # 和 p9 一样只看最新价
        self._tick(97.9, raises=True)
        self.assertEqual(self._pos()["status"], "CLOSED")

    def test_wick_check_can_be_disabled(self):
        self._open_legacy("w8", entry=100.0, stop=98.0, tp1=103.0, tp2=106.0, qty=10.0)
        with mock.patch.dict(os.environ, {"WICK_CHECK": "false"}):
            self._tick(100.5, self._bars((100.8, 97.0)))
        self.assertEqual(self._pos()["status"], "OPEN")
        self.assertNotIn("wick_since", self._preview())


class BacktestLadderTests(unittest.TestCase):
    PATH = [(100,) * 4, (100, 101.3, 99.9, 100.4), (100.4, 100.5, 99.8, 100.0), (100, 100, 96, 97)]

    def test_backtest_runs_the_same_ladder(self):
        on = one(self.PATH)
        self.assertEqual(on["exit_reasons"], {"STOP_LOSS": 1})
        self.assertGreater(on["net_pnl_usdt"], -150)  # 保本附近出场，只亏手续费滑点
        with risk.override(ladder_on=0.0):
            off = one(self.PATH)
        self.assertLess(off["net_pnl_usdt"], -300)  # 没有阶梯：一路打到原始止损

    def test_ladder_never_stops_a_trade_that_would_not_have_been_stopped_by_wick_alone(self):
        # 价格一路向上不回头：阶梯不应该提前出场
        r = one([(100,) * 4, (100, 101.3, 99.9, 101.0), (101, 102.5, 100.9, 102.2), (102.2, 107, 102, 106)])
        self.assertGreater(r["net_pnl_usdt"], 0)

    def test_compare_supports_ladder_params(self):
        data = {"BTCUSDT": series(2000, 1), "AAAUSDT": series(2000, 2)}
        for param, val, cur in (("LADDER_BE_R", 1.0, 0.5), ("LADDER_ON", 0.0, 1.0), ("LADDER_LOCK_PROFIT_R", 0.3, 0.5)):
            res = bt.compare(data, 1000.0, param, val)
            self.assertTrue(res["ok"], res)
            self.assertEqual((res["current"], res["suggested"]), (cur, val))
            self.assertIn(res["result"], ("回测支持", "回测不支持", "样本不足"))

    def test_validate_endpoint_accepts_ladder_params_within_bounds(self):
        with mock.patch.dict(os.environ, {"NEXUS_ADMIN_TOKEN": "t"}), \
                mock.patch.object(main.threading, "Thread") as th:
            main._BACKTEST["running"] = False
            ok = main.review_validate({"param": "LADDER_BE_R", "suggested": 1.0}, "t")
            self.assertTrue(ok["ok"])
            th.assert_called_once()
            main._BACKTEST["running"] = False
            for bad in ({"param": "LADDER_BE_R", "suggested": 5}, {"param": "LADDER_ON", "suggested": 2}):
                self.assertEqual(main.review_validate(bad, "t").status_code, 400)
            main._BACKTEST["running"] = False

    def test_review_does_not_auto_propose_ladder_params(self):
        self.assertTrue(set(review_engine.LADDER_VALIDATE).isdisjoint(review_engine.TUNABLE))


class VersionTests(unittest.TestCase):
    def test_version(self):
        self.assertEqual(main.VERSION, "2.0.0-p22")
        self.assertEqual(main.app.version, "2.0.0-p22")


del P9  # 只借用夹具，不让 unittest 把 p9 的用例再跑一遍

if __name__ == "__main__":
    unittest.main()
