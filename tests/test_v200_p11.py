"""v2.0.0-p11：实盘阶梯保护（_okx_call 全部 mock，全部离线）。

实盘开仓成功后写 live_positions 表；引擎每 60 秒监控：在管仓浮盈到 0.5R
移保本、到 1R 锁 +0.5R（档位复用 p10 的 LADDER_* 参数），TP1 后叠加 2×ATR
跟踪；改止损只用 amend-algos 原地改，不撤单重挂。开关关着或 DRY_RUN=true
时绝不碰 OKX。halt 只拦开新单，不拦保护性移止损。
"""
import json, os, sys, time, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
import market_router
import risk_engine as risk
import test_v200_p1_webhook as p1
from test_v200_p1_webhook import main


class FakeOkx:
    """只认监控要调的三个 OKX 接口，其余调用即报错，防测试漏 mock。"""

    def __init__(self):
        self.calls = []  # (method, path, params, body)
        self.positions = []  # /account/positions 的 data
        self.algos = []  # orders-algo-pending 的 data
        self.amend_fail = False
        self.raise_on = None  # 某个 path 直接抛异常（模拟 OKX 挂掉）

    def __call__(self, method, path, params=None, body=None):
        self.calls.append((method, path, params, body))
        if self.raise_on == path:
            raise RuntimeError("okx down")
        if path == "/api/v5/account/positions":
            return {"code": "0", "data": list(self.positions)}
        if path == "/api/v5/trade/orders-algo-pending":
            return {"code": "0", "data": list(self.algos)}
        if path == "/api/v5/trade/amend-algos":
            if self.amend_fail:
                return {"code": "1", "msg": "amend rejected", "data": []}
            return {"code": "0", "data": [{"algoId": (body or {}).get("algoId"), "sCode": "0"}]}
        raise AssertionError(f"unexpected okx call {method} {path}")

    def amends(self):
        return [b for (m, p, _, b) in self.calls if p == "/api/v5/trade/amend-algos"]


def _pos(inst, qty, avg_px="100"):
    return {"instId": inst, "pos": str(qty), "avgPx": avg_px,
            "posSide": "net", "mgnMode": "isolated"}


def _algo(algo_id, inst, tp, sl):
    return {"algoId": algo_id, "instId": inst, "tpTriggerPx": str(tp),
            "slTriggerPx": str(sl), "state": "live"}


class LiveLadderTests(unittest.TestCase):
    def setUp(self):
        p1.WebhookGateTests.setUp(self)
        # 每个用例从空实盘账本开始
        main._paper_init()
        with main._paper_connect() as conn:
            for t in ("live_positions", "live_events"):
                conn.execute(f"DELETE FROM {t}")
            conn.commit()
        main._OPEN_LIVE_POSITIONS.clear()
        self.okx = FakeOkx()
        self.env = mock.patch.dict(os.environ, {
            "OKX_API_KEY": "k", "OKX_API_SECRET": "s", "OKX_API_PASSPHRASE": "p",
            "DRY_RUN": "false", "WICK_CHECK": "false"})
        self.env.start()
        self.live_patch = mock.patch.object(main, "_LIVE_ENABLED", True)
        self.live_patch.start()
        self.rules = {"instId": "BTC-USDT-SWAP", "ctVal": 0.01, "ctValCcy": "USDT",
                      "baseCcy": "BTC", "lotSz": 0.01, "minSz": 0.01, "tickSz": 0.01, "ctMult": 1.0}
        self.rules_patch = mock.patch.object(market_router, "instrument_size_rules",
                                             return_value=self.rules)
        self.rules_patch.start()

    def tearDown(self):
        self.rules_patch.stop()
        self.live_patch.stop()
        self.env.stop()
        main._OPEN_LIVE_POSITIONS.clear()
        p1.WebhookGateTests.tearDown(self)

    # -- helpers ------------------------------------------------------
    def _seed_live(self, sid="lv-1", symbol="BTCUSDT", inst="BTC-USDT-SWAP", side="LONG",
                   entry=100.0, stop=98.0, tp1=102.0, tp2=104.0, qty=1.0,
                   algos=("a1", "a2"), atr=1.0, r=2.0):
        with main._paper_connect() as conn:
            main._live_record_open(conn, sid, symbol, inst, side, entry, stop, tp1, tp2,
                                   qty, list(algos), atr, r)
            conn.commit()
        # 开仓时的 OCO 与持仓默认都在 OKX 上
        self.okx.positions = [_pos(inst, qty)]
        self.okx.algos = [_algo(a, inst, tp1 if a == algos[0] else tp2, stop) for a in algos]

    def _run(self, price, bars=None):
        tickers = {"BTCUSDT": {"last": str(price)}, "ETHUSDT": {"last": "3000"}}
        real = market_router.cached_candles

        def fake_candles(sym, itv, lim=100, ttl=45):
            if itv == "1m":
                return bars or []
            return real(sym, itv, lim, ttl)

        with mock.patch.object(main, "_okx_call", side_effect=self.okx), \
                mock.patch.object(market_router, "get_tickers", return_value=tickers), \
                mock.patch.object(market_router, "cached_candles", side_effect=fake_candles):
            return main._live_ladder_cycle()

    def _row(self, sid="lv-1"):
        with main._paper_connect() as conn:
            return dict(conn.execute("SELECT * FROM live_positions WHERE signal_id=?", (sid,)).fetchone())

    def _events(self, sid="lv-1"):
        with main._paper_connect() as conn:
            return [json.loads(r["detail_json"]) for r in conn.execute(
                "SELECT detail_json FROM live_events WHERE signal_id=? AND event='STOP_MOVED'",
                (sid,)).fetchall()]

    def _breakeven(self, entry=100.0):
        c = risk.cost_rate()
        return main._fmt_px(entry * (1 + c) / (1 - c), 0.01)

    # -- version ------------------------------------------------------
    def test_version_p11(self):
        self.assertEqual(main.VERSION, "2.0.0-p30")
        self.assertEqual(main.health()["version"], "2.0.0-p30")

    # -- ladder amends --------------------------------------------------
    def test_half_r_amends_both_ocos_to_breakeven(self):
        self._seed_live()
        res = self._run(101)  # f = 0.5，TP1（102）还没到
        self.assertTrue(res["ok"])
        amends = self.okx.amends()
        self.assertEqual(len(amends), 2)
        for b in amends:
            self.assertEqual(b["newSlTriggerPx"], self._breakeven())
            self.assertIn(b["algoId"], ("a1", "a2"))
            self.assertNotIn("newTpTriggerPx", b)  # 止盈触发价不动
        row = self._row()
        self.assertAlmostEqual(row["stop"], 100 * (1 + risk.cost_rate()) / (1 - risk.cost_rate()))
        ev = self._events()
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["ladder_r"], 0.5)
        self.assertEqual(ev[0]["from"], 98.0)
        self.assertAlmostEqual(ev[0]["to"], row["stop"])
        self.assertEqual(ev[0]["price"], 101)
        self.assertEqual(ev[0]["algoIds"], ["a1", "a2"])
        self.assertEqual(ev[0]["symbol"], "BTCUSDT")
        self.assertEqual(ev[0]["side"], "LONG")

    def test_one_r_locks_half_r(self):
        self._seed_live()
        self._run(102)  # f = 1.0
        amends = self.okx.amends()
        self.assertEqual(len(amends), 2)
        self.assertEqual({b["newSlTriggerPx"] for b in amends}, {"101.00"})
        self.assertEqual(self._row()["stop"], 101.0)
        self.assertEqual(self._events()[0]["ladder_r"], 1.0)

    def test_below_half_r_no_amend(self):
        self._seed_live()
        self._run(100.9)  # f = 0.45
        self.assertEqual(self.okx.amends(), [])
        self.assertEqual(self._row()["stop"], 98.0)
        self.assertEqual(self._events(), [])

    def test_amend_failure_keeps_old_stop_and_retries(self):
        self._seed_live()
        self.okx.amend_fail = True
        res = self._run(102)
        self.assertTrue(res["ok"])
        self.assertTrue(any(a.get("action") == "amend_failed" for a in res["actions"]))
        self.assertEqual(self._row()["stop"], 98.0)  # 旧止损保留
        self.assertEqual(self._events(), [])
        self.okx.amend_fail = False
        self._run(102)  # 下轮重试
        self.assertEqual(self._row()["stop"], 101.0)
        self.assertEqual(len(self._events()), 1)

    # -- gates: never touch OKX -----------------------------------------
    def test_dry_run_never_calls_okx(self):
        self._seed_live()
        with mock.patch.dict(os.environ, {"DRY_RUN": "true"}):
            res = self._run(102)
        self.assertFalse(res.get("live", True))
        self.assertEqual(self.okx.calls, [])
        self.assertEqual(self._row()["stop"], 98.0)

    def test_switch_off_never_calls_okx(self):
        self._seed_live()
        with mock.patch.object(main, "_LIVE_ENABLED", False):
            res = self._run(102)
        self.assertFalse(res.get("live", True))
        self.assertEqual(self.okx.calls, [])
        self.assertEqual(self._row()["stop"], 98.0)

    def test_live_ladder_off_never_calls_okx(self):
        self._seed_live()
        with mock.patch.dict(os.environ, {"LIVE_LADDER_ON": "0"}):
            res = self._run(102)
        self.assertFalse(res.get("live_ladder_on", True))
        self.assertEqual(self.okx.calls, [])
        self.assertEqual(self._row()["stop"], 98.0)

    def test_live_ladder_off_paper_ladder_still_works(self):
        # LIVE_LADDER_ON 只关实盘阶梯，模拟盘阶梯用 LADDER_ON，不受影响
        # v2.0.0-p14：夹具数量 1.0（保证金 100×1/20=5U，本金 15U 放得下；
        # 原来 10.0 保证金 50U，平账上开不出来）。
        with mock.patch.dict(os.environ, {"LIVE_LADDER_ON": "0"}):
            main._paper_open_from_webhook(
                {"signal_id": "p11-paper", "symbol": "AAAUSDT", "direction": "LONG"},
                {"entry": 100.0, "stop": 98.0, "tp1": 103.0, "tp2": 106.0, "quantity": 1.0})
            t = {"AAAUSDT": {"last": "101"}}
            with mock.patch.object(market_router, "get_tickers", return_value=t):
                main._paper_engine_cycle()
        with main._paper_connect() as conn:
            row = dict(conn.execute("SELECT * FROM paper_positions").fetchone())
        self.assertGreater(row["stop"], 100.0)

    # -- reconciliation ---------------------------------------------------
    def test_unknown_okx_position_untouched(self):
        self._seed_live()
        self.okx.positions.append(_pos("ETH-USDT-SWAP", 2.0, "3000"))
        self.okx.algos.append(_algo("e1", "ETH-USDT-SWAP", 3100, 2900))
        res = self._run(101)
        self.assertEqual({b["algoId"] for b in self.okx.amends()}, {"a1", "a2"})
        self.assertTrue(any(a.get("action") == "skipped_unknown_live_position"
                            and a.get("instId") == "ETH-USDT-SWAP" for a in res["actions"]))

    def test_tp1_gone_remaining_oco_still_amended(self):
        # TP1 那张 OCO 已成交消失，只剩 TP2 那张；剩余张数减半
        self._seed_live()
        self.okx.positions = [_pos("BTC-USDT-SWAP", 0.5)]
        self.okx.algos = [_algo("a2", "BTC-USDT-SWAP", 104, 98)]
        self._run(102)
        amends = self.okx.amends()
        self.assertEqual(len(amends), 1)
        self.assertEqual(amends[0]["algoId"], "a2")
        self.assertEqual(amends[0]["newSlTriggerPx"], "101.00")
        with main._paper_connect() as conn:
            meta = json.loads(self._row()["meta_json"])
        self.assertTrue(meta["tp1_done"])

    def test_trail_takes_better_after_tp1(self):
        # TP1 后：跟踪价（best 104 − 2×ATR 1.0 = 102）超过阶梯的 +0.5R（101），取跟踪
        self._seed_live()
        with main._paper_connect() as conn:
            conn.execute("UPDATE live_positions SET best_price=104.0 WHERE signal_id='lv-1'")
            conn.commit()
        self.okx.positions = [_pos("BTC-USDT-SWAP", 0.5)]
        self.okx.algos = [_algo("a2", "BTC-USDT-SWAP", 104, 98)]
        self._run(102)
        self.assertEqual(self.okx.amends()[0]["newSlTriggerPx"], "102.00")
        self.assertEqual(self._row()["stop"], 102.0)

    def test_restart_recovery_refinds_managed_position(self):
        self._seed_live()
        main._OPEN_LIVE_POSITIONS.clear()  # 模拟重启：内存字典丢了
        self._run(101)
        self.assertIn("BTCUSDT", main._OPEN_LIVE_POSITIONS)
        self.assertEqual(len(self.okx.amends()), 2)

    def test_position_closed_marks_record_closed(self):
        self._seed_live()
        self.okx.positions = []
        self.okx.algos = []
        res = self._run(101)
        row = self._row()
        self.assertEqual(row["status"], "CLOSED")
        self.assertIsNotNone(row["closed_at"])
        self.assertNotIn("BTCUSDT", main._OPEN_LIVE_POSITIONS)
        self.assertEqual(self.okx.amends(), [])
        self.assertTrue(any(a.get("action") == "marked_closed" for a in res["actions"]))

    def test_no_ocos_but_position_open_marks_closed_with_warning(self):
        self._seed_live()
        self.okx.algos = []  # 保护单全没了，持仓还在：裸仓
        res = self._run(101)
        self.assertEqual(self._row()["status"], "CLOSED")
        self.assertTrue(any(a.get("action") == "closed_no_protection_left" for a in res["actions"]))
        self.assertEqual(self.okx.amends(), [])

    def test_okx_error_does_not_kill_monitor(self):
        self._seed_live()
        self.okx.raise_on = "/api/v5/account/positions"
        res = self._run(101)
        self.assertFalse(res["ok"])
        self.assertIn("error", res)
        self.assertEqual(self._row()["status"], "OPEN")  # 什么都没动
        self.okx.raise_on = None
        res2 = self._run(101)  # 下一轮恢复
        self.assertTrue(res2["ok"])
        self.assertEqual(len(self.okx.amends()), 2)

    def test_wick_triggers_ladder(self):
        # WICK_CHECK 开：最新价 100.5 没到档，但 1m 影线冲到 102.5（f=1.25）→ 锁 +0.5R
        self._seed_live()
        base = int(time.time() * 1000) // 60000 * 60000 + 60000
        bars = [{"time": base, "open": 100.0, "high": 102.5, "low": 100.0,
                 "close": 100.5, "volume": 1}]
        with mock.patch.dict(os.environ, {"WICK_CHECK": "true"}):
            self._run(100.5, bars=bars)
        self.assertEqual(self.okx.amends()[0]["newSlTriggerPx"], "101.00")

    def test_halt_does_not_block_ladder(self):
        self._seed_live()
        with mock.patch.object(main, "_ENTRIES_HALTED", True):
            self._run(101)
        self.assertEqual(len(self.okx.amends()), 2)
        self.assertGreater(self._row()["stop"], 100.0)
