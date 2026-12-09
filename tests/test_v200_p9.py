"""v2.0.0-p9：浮盈保护阶梯（全部离线）。

p7 的缺陷：止损只在 TP1 触发后才动（移到保本），且只对 risk_model=="v2"
的仓；TP1 之前止损完全不动，浮盈没到 TP1 就全吐回去（昨晚账本权益
约 35 USDT 跌回约 14 USDT）。p9 改成阶梯：浮盈到 0.5R 止损移到保本，
浮盈到 1R 锁定 +0.5R，之后与 TP1 后的 2×ATR 跟踪取更有利者；对所有
未平模拟仓都跑，不论 tp1_done、不论有没有 risk_model。TP1/TP2 不变。
"""
import json, os, sys, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
import risk_engine as risk
import market_router
import test_v200_p1_webhook as p1
from test_v200_p1_webhook import main, _Req


class LadderPureTests(unittest.TestCase):
    def test_long_half_r_moves_to_breakeven(self):
        stop, rung = risk.ladder_stop("LONG", 100, 98, 101, 2.0)
        self.assertEqual(rung, 0.5)
        self.assertAlmostEqual(stop, 100 * (1 + risk.cost_rate()) / (1 - risk.cost_rate()))
        self.assertGreater(stop, 100)

    def test_long_one_r_locks_half_r(self):
        stop, rung = risk.ladder_stop("LONG", 100, 98, 102, 2.0)
        self.assertEqual((stop, rung), (101, 1.0))
        # 浮盈再大，锁定的也是 +0.5R（跟踪止盈是 TP1 后 trail_stop 的事）
        self.assertEqual(risk.ladder_stop("LONG", 100, 98, 103, 2.0), (101, 1.0))

    def test_long_below_half_r_no_move(self):
        self.assertEqual(risk.ladder_stop("LONG", 100, 98, 100.9, 2.0), (98, None))
        self.assertEqual(risk.ladder_stop("LONG", 100, 98, 100, 2.0), (98, None))

    def test_short_mirror(self):
        stop, rung = risk.ladder_stop("SHORT", 100, 102, 99, 2.0)
        self.assertEqual(rung, 0.5)
        self.assertAlmostEqual(stop, 100 * (1 - risk.cost_rate()) / (1 + risk.cost_rate()))
        self.assertLess(stop, 100)
        self.assertEqual(risk.ladder_stop("SHORT", 100, 102, 98, 2.0), (99, 1.0))
        self.assertEqual(risk.ladder_stop("SHORT", 100, 102, 100.9, 2.0), (102, None))

    def test_stop_never_moves_back(self):
        # 止损已经移到 101，价格回落到 100.5（f=0.25）：阶梯不给新价，
        # 返回原止损 101，不往回挪。
        self.assertEqual(risk.ladder_stop("LONG", 100, 101, 100.5, 2.0), (101, None))
        # 价格再涨回 102，锁的还是 101，不会因为“重新算”变差
        self.assertEqual(risk.ladder_stop("LONG", 100, 101, 102, 2.0), (101, 1.0))

    def test_invalid_r_no_move(self):
        self.assertEqual(risk.ladder_stop("LONG", 100, 98, 105, 0), (98, None))
        self.assertEqual(risk.ladder_stop("LONG", 100, 98, 105, None), (98, None))

    def test_float_dust_at_exactly_one_r(self):
        # 回归：TP1 价 - 入场价的浮点结果比存的 R 小约 1e-15，f 会算成
        # 0.9999999999999973，没有容差会掉进 0.5 档。数值取自 p9-6 夹具
        # 实测（entry 123.9158136192098，R 1.9888604418192468，
        # TP1 125.90467406102904）。
        stop, rung = risk.ladder_stop("LONG", 123.9158136192098, 121.92695317739056,
                                      125.90467406102904, 1.9888604418192468)
        self.assertEqual(rung, 1.0)
        self.assertAlmostEqual(stop, 123.9158136192098 + 0.5 * 1.9888604418192468)


class PaperLadderTests(unittest.TestCase):
    _payload, _events = p1.WebhookGateTests._payload, p1.WebhookGateTests._events

    def setUp(self):
        p1.WebhookGateTests.setUp(self)
        os.environ["SIGNAL_MIN_SCORE"] = "0"
        self.price = self.up1[-1]["close"]
        self.db = mock.patch.object(main, "_AI_CAPITAL_USDT", 1000.0); self.db.start()

    def tearDown(self):
        self.db.stop()
        os.environ.pop("RISK_V2", None)
        p1.WebhookGateTests.tearDown(self)

    def _tick(self, price):
        t = {"AAAUSDT": {"last": str(price)}}
        with mock.patch.object(market_router, "get_tickers", return_value=t):
            return main._paper_engine_cycle()

    def _pos(self):
        with main._paper_connect() as conn:
            return dict(conn.execute("SELECT * FROM paper_positions").fetchone())

    def _preview(self):
        return json.loads(self._pos()["preview_json"])

    def _stop_moved(self, sid):
        with main._paper_connect() as conn:
            return [json.loads(r["detail_json"]) for r in conn.execute(
                "SELECT detail_json FROM paper_events WHERE signal_id=? AND event='STOP_MOVED'",
                (sid,)).fetchall()]

    def _open_legacy(self, sid, side="LONG", entry=100.0, stop=98.0,
                     tp1=103.0, tp2=106.0, qty=10.0):
        # 老仓：没有 risk_model、没有 atr，tp1/tp2 故意离远一点，
        # 让阶梯在 TP1 触发前单独可测。
        main._paper_open_from_webhook({"signal_id": sid, "symbol": "AAAUSDT", "direction": side},
                                      {"entry": entry, "stop": stop, "tp1": tp1, "tp2": tp2,
                                       "quantity": qty})

    def test_ladder_half_r_moves_to_breakeven_before_tp1(self):
        self._open_legacy("p9-1")
        self._tick(101)  # f = 0.5，TP1（103）还没到
        p = self._pos()
        self.assertGreater(p["stop"], 100)
        self.assertAlmostEqual(p["stop"], 100 * (1 + risk.cost_rate()) / (1 - risk.cost_rate()))
        self.assertEqual((p["tp1"], p["tp2"]), (103, 106))  # TP1/TP2 不动
        self.assertEqual([d["ladder_r"] for d in self._stop_moved("p9-1")], [0.5])

    def test_ladder_one_r_locks_half_r_before_tp1(self):
        self._open_legacy("p9-2")
        self._tick(102)  # f = 1.0，TP1（103）还没到
        self.assertEqual(self._pos()["stop"], 101)
        self.assertEqual([d["ladder_r"] for d in self._stop_moved("p9-2")], [1.0])

    def test_ladder_below_half_r_no_move(self):
        self._open_legacy("p9-3")
        self._tick(100.9)  # f = 0.45
        self.assertEqual(self._pos()["stop"], 98)
        self.assertEqual(self._stop_moved("p9-3"), [])

    def test_ladder_never_moves_back_and_r_is_frozen(self):
        self._open_legacy("p9-4")
        self._tick(102)  # f = 1.0，止损锁到 101
        self.assertEqual(self._pos()["stop"], 101)
        self._tick(100.5)  # 价格回落，止损不往回挪
        self.assertEqual(self._pos()["stop"], 101)
        self._tick(100.9)
        self.assertEqual(self._pos()["stop"], 101)
        # R 在第一次循环就补进 preview，止损移动后不再变
        self.assertEqual(self._preview()["r_distance"], 2.0)

    def test_legacy_short_without_atr_uses_stop_distance(self):
        # SHORT 老仓：没有 atr，R 取 |entry - 止损| = 2
        self._open_legacy("p9-5", side="SHORT", entry=100.0, stop=102.0, tp1=97.0, tp2=94.0)
        self._tick(99)  # f = 0.5
        p = self._pos()
        self.assertNotIn("atr", self._preview())
        self.assertEqual(self._preview()["r_distance"], 2.0)
        self.assertLess(p["stop"], 100)
        self.assertAlmostEqual(p["stop"], 100 * (1 - risk.cost_rate()) / (1 + risk.cost_rate()))

    def test_tp1_then_trail_takes_better_of_ladder_and_trail(self):
        main.webhook_signal(_Req(), self._payload("p9-6"))
        p = self._pos(); pv = self._preview()
        entry, r, atr = p["entry"], p["entry"] - p["stop"], pv["atr"]
        be = entry * (1 + risk.cost_rate()) / (1 - risk.cost_rate())
        self._tick(p["tp1"])
        moved = self._pos()
        # 到 TP1 那刻：阶梯锁 entry+0.5R，跟踪给 tp1-2×ATR，取更优者
        self.assertAlmostEqual(moved["stop"],
                               max(entry + 0.5 * r, entry + r - 2 * atr, be))
        self.assertGreaterEqual(moved["stop"], entry + 0.5 * r)
        self._tick(entry + 1.8 * r)
        trailed = self._pos()["stop"]
        # 价格继续涨：跟踪价 (entry+1.8R)-2×ATR 超过阶梯的 +0.5R，跟踪赢
        self.assertAlmostEqual(trailed, max(moved["stop"], entry + 1.8 * r - 2 * atr))
        self.assertGreater(trailed, entry + 0.5 * r)
        self.assertEqual((moved["tp1"], moved["tp2"]), (p["tp1"], p["tp2"]))

    def test_tp1_tp2_unchanged_by_ladder(self):
        self._open_legacy("p9-7")
        self._tick(102)
        p = self._pos()
        self.assertEqual(p["stop"], 101)
        self.assertEqual((p["tp1"], p["tp2"]), (103, 106))

    def test_replay_last_night_profit_then_reversal(self):
        # 贴近昨晚：浮盈到 1.5R 后价格反转。没有阶梯时，TP1 只锁半仓，
        # 剩下半仓一路回到原始止损 98；有阶梯，剩下半仓应在 +0.5R 出场。
        self._open_legacy("p9-8", entry=100.0, stop=98.0, tp1=102.0, tp2=106.0, qty=10.0)
        self._tick(103)  # f = 1.5：TP1 平半仓，止损锁到 101
        p = self._pos()
        self.assertEqual(p["tp1_done"], 1)
        self.assertEqual(p["remaining_qty"], 5.0)
        self.assertEqual(p["stop"], 101)
        self._tick(101)  # 价格反转打到阶梯止损
        p = self._pos()
        self.assertEqual(p["status"], "CLOSED")
        with main._paper_connect() as conn:
            exits = [(r["event"], json.loads(r["detail_json"])["exit_price"])
                     for r in conn.execute(
                         "SELECT event, detail_json FROM paper_events WHERE signal_id=? "
                         "AND event IN ('TP1_HALF_CLOSE','STOP_LOSS','TRAILING_STOP') ORDER BY rowid",
                         ("p9-8",)).fetchall()]
        # p10：被阶梯抬过的止损出场是保护性出场，记 TRAILING_STOP，不再记成 STOP_LOSS
        self.assertEqual(exits, [("TP1_HALF_CLOSE", 102.0), ("TRAILING_STOP", 101.0)])
        # 剩下半仓在 +0.5R 出场，不是保本（约 100.14），更不是原始止损 98
        self.assertAlmostEqual(p["realized_pnl"], 5 * 2.0 + 5 * 1.0)

    def test_new_v2_open_stores_r_distance(self):
        res = main.webhook_signal(_Req(), self._payload("p9-9"))
        self.assertTrue(res["paper_trade_opened"], res)
        p = self._pos(); pv = self._preview()
        self.assertEqual(pv["risk_model"], "v2")
        self.assertAlmostEqual(pv["r_distance"], p["entry"] - p["stop"])
        self.assertAlmostEqual(pv["r_distance"],
                               max(pv["atr"] * 2.0, p["entry"] * 0.004))

    def test_new_v1_open_stores_r_distance(self):
        os.environ["RISK_V2"] = "false"
        res = main.webhook_signal(_Req(), self._payload("p9-10"))
        self.assertTrue(res["paper_trade_opened"], res)
        p = self._pos(); pv = self._preview()
        self.assertNotIn("risk_model", pv)
        self.assertAlmostEqual(pv["r_distance"], abs(p["entry"] - p["stop"]))

    def test_version_is_p9(self):
        self.assertEqual(main.VERSION, "2.0.0-p16")
        self.assertEqual(main.health()["version"], "2.0.0-p16")


if __name__ == "__main__":
    unittest.main()
