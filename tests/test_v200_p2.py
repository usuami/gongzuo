"""v2.0 阶段 2：风险管理测试（离线，SQLite 临时库）。"""
import json, os, sys, tempfile, unittest
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
import risk_engine as risk
import market_router
import test_v200_p1_webhook as p1
from test_v200_p1_webhook import main, _Req


def state(**kw):
    base = {"equity": 100.0, "capital": 100.0, "drawdown_pct": 0.0, "losing_streak": 0, "day_pnl": 0.0,
            "open_risk": 0.0, "open_risk_long": 0.0, "open_risk_short": 0.0, "open_notional": 0.0}
    return {**base, **kw}


def budget(st, score=85, atr_pct=1.0, side="LONG"):
    return risk.risk_budget(st, side, score, atr_pct, 0.04, 20)


class PureRiskTests(unittest.TestCase):
    def test_atr_levels_both_sides_and_dynamic_tp2(self):
        a = risk.atr_levels("LONG", 100, 1.0, 85)
        self.assertEqual((a["stop"], a["tp1"], a["tp2"]), (98, 102, 106))
        b = risk.atr_levels("SHORT", 100, 1.0, 65)
        self.assertEqual((b["stop"], b["tp1"], b["tp2"]), (102, 98, 96))

    def test_atr_stop_floor_ceiling_and_missing(self):
        self.assertAlmostEqual(risk.atr_levels("LONG", 100, 0.01, 85)["stop"], 99.6)
        self.assertFalse(risk.atr_levels("LONG", 100, 5.0, 85)["ok"])
        self.assertFalse(risk.atr_levels("LONG", 100, None, 85)["ok"])

    def test_size_only_shrinks(self):
        self.assertAlmostEqual(budget(state())["risk_usdt"], 4.0)
        self.assertAlmostEqual(budget(state(), score=75)["risk_usdt"], 3.0)
        self.assertAlmostEqual(budget(state(), score=None)["risk_usdt"], 2.0)
        self.assertAlmostEqual(budget(state(), atr_pct=3)["risk_usdt"], 3.0)
        self.assertAlmostEqual(budget(state(losing_streak=3, drawdown_pct=11))["risk_usdt"], 1.0)

    def test_portfolio_limits(self):
        self.assertAlmostEqual(budget(state(open_risk=10, open_risk_short=10))["risk_usdt"], 2.0)
        self.assertIn("总风险", budget(state(open_risk=12))["reason"])
        self.assertIn("同方向", budget(state(open_risk=8, open_risk_long=8))["reason"])
        self.assertTrue(budget(state(open_risk=8, open_risk_long=8), side="SHORT")["ok"])
        self.assertIn("当日", budget(state(day_pnl=-8))["reason"])
        self.assertIn("回撤", budget(state(drawdown_pct=20))["reason"])

    def test_trailing_only_moves_favourably(self):
        stop, best = risk.trail_stop("LONG", 100, 98, 100, 102, 1.0)
        self.assertGreater(stop, 100)  # 保本（含成本）
        stop2, best2 = risk.trail_stop("LONG", 100, stop, best, 105, 1.0)
        self.assertEqual((stop2, best2), (103, 105))
        self.assertEqual(risk.trail_stop("LONG", 100, stop2, best2, 103.5, 1.0)[0], 103)
        s, b = risk.trail_stop("SHORT", 100, 102, 100, 95, 1.0)
        self.assertEqual((s, b), (97, 95))

    def test_account_state(self):
        now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
        closed = lambda pnl, t: {"status": "CLOSED", "side": "LONG", "entry": 1, "remaining_qty": 0,
                                 "realized_pnl": pnl, "fees_paid": 0, "closed_at": t}
        ev = [{"event": "STOP_LOSS", "created_at": "2026-12-08T01:00:00", "detail": {"gross_pnl": -3, "fee": 0.1}},
              {"event": "STOP_LOSS", "created_at": "2026-12-07T01:00:00", "detail": {"gross_pnl": -9, "fee": 0}}]
        s = risk.account_state(100, [closed(10, "1"), closed(-5, "2"), closed(-6, "3")], ev, now)
        self.assertEqual(s["losing_streak"], 2)
        self.assertAlmostEqual(s["drawdown_pct"], 10.0)
        self.assertAlmostEqual(s["day_pnl"], -3.1)
        self.assertAlmostEqual(s["equity"], 99.0)


class PaperFlowTests(unittest.TestCase):
    # 复用阶段 1 的离线行情夹具，但不重复执行它的用例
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

    def test_open_uses_atr_stop_and_loss_stays_within_budget(self):
        # v2.0.0-p7：这个夹具的信号评分高（强上涨趋势），模拟盘按目标杠杆
        # 20x 开仓，单笔风险不再是 4% 预算，而是 20x × 止损距离。断言仍
        # 校验 ATR 止损价位、仓位风险与预览一致、杠杆确为 20x。
        res = main.webhook_signal(_Req(), self._payload("p2-1"))
        self.assertTrue(res["paper_trade_opened"], res)
        p = self._pos(); pv = json.loads(p["preview_json"])
        self.assertEqual(pv["risk_model"], "v2")
        self.assertAlmostEqual(p["entry"] - p["stop"], max(2 * pv["atr"], p["entry"] * 0.004))
        self.assertLessEqual(risk.position_risk(p), pv["risk_usdt"] + 1e-9)
        self.assertEqual(pv["leverage"], 20)
        self.assertGreater(pv["risk_usdt"], 40.0)

    def test_tp1_then_trailing_stop(self):
        main.webhook_signal(_Req(), self._payload("p2-2"))
        p = self._pos(); r = p["entry"] - p["stop"]
        self._tick(p["tp1"])
        moved = self._pos()
        self.assertEqual(moved["tp1_done"], 1)
        self.assertGreater(moved["stop"], p["entry"])
        self.assertAlmostEqual(risk.position_risk(moved), 0)
        self._tick(p["entry"] + 1.8 * r)
        trailed = self._pos()["stop"]
        self.assertGreater(trailed, moved["stop"])
        self._tick(trailed - 0.001)
        self.assertEqual(self._pos()["status"], "CLOSED")
        self.assertIn("TRAILING_STOP", self._events("p2-2"))

    def test_gap_through_stop_fills_at_worse_price(self):
        main.webhook_signal(_Req(), self._payload("p2-3"))
        gap = self._pos()["stop"] * 0.98
        res = self._tick(gap)
        self.assertAlmostEqual(res["actions"][0]["exit"], gap)

    def test_legacy_position_gets_ladder_protection(self):
        # v2.0.0-p9：老仓（没有 risk_model、没有 atr）不再保持旧行为，
        # 阶梯用 |entry - 当前止损| 当 1R（止损从没动过，就是原始止损），
        # 浮盈到 1R 以上止损移到锁定 +0.5R。TP1 102 先平半仓，再走阶梯。
        main._paper_open_from_webhook({"signal_id": "old", "symbol": "AAAUSDT", "direction": "LONG"},
                                      {"entry": 100, "stop": 98, "tp1": 102, "tp2": 104, "quantity": 1})
        self._tick(102.5)
        p = self._pos()
        self.assertEqual(p["stop"], 101)  # entry + 0.5R，R = |100 - 98| = 2
        self.assertEqual(json.loads(p["preview_json"])["r_distance"], 2.0)

    def test_portfolio_reject_is_logged(self):
        # v2.0.0-p7：模拟盘取消了组合风险上限，组合上限本身不再拒单。
        # v2.0.0-p14：取而代之的是逐仓保证金门——大额持仓已锁 100U 保证金，
        # 可用只剩 900U，新信号（保证金约 1000U）被保证金门拒绝，且拒绝
        # 记进 paper_signals（面板能看到为什么没开）。实盘的组合限制未动
        # （在 risk_budget unlimited=False 路径上另有测试）。
        main._paper_open_from_webhook({"signal_id": "big", "symbol": "BBBUSDT", "direction": "LONG"},
                                      {"entry": 100, "stop": 90, "tp1": 110, "tp2": 120, "quantity": 20})
        res = main.webhook_signal(_Req(), self._payload("p2-4"))
        self.assertFalse(res.get("paper_trade_opened"), res)
        self.assertIn("保证金不足", res.get("reason", ""))
        with main._paper_connect() as conn:
            row = conn.execute(
                "SELECT status, reason FROM paper_signals WHERE signal_id='p2-4'").fetchone()
        self.assertEqual(row["status"], "rejected")
        self.assertIn("保证金不足", row["reason"])

    def test_rollback_switch_restores_swing_stop(self):
        os.environ["RISK_V2"] = "false"
        res = main.webhook_signal(_Req(), self._payload("p2-5"))
        self.assertTrue(res["paper_trade_opened"], res)
        self.assertNotIn("risk_model", json.loads(self._pos()["preview_json"]))



if __name__ == "__main__":
    unittest.main()
