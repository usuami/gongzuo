"""v2.0.0-p13：模拟盘最多同时 6 个仓（全部离线）。

p7 起模拟盘不设仓位上限，每单独立按 10U 算名义、不扣已用保证金，
18 个仓总名义约 1343U、总风险敞口约 31.27U——真实账户早爆仓了。
p13 把模拟盘上限收回 6 个仓：上限只拦新开单，已有仓不动；webhook
和策略竞赛都走 _paper_open_from_webhook，一个口子就够了。实盘仍是
最多 5 个仓，不动。
"""
import os, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
from test_v200_p1_webhook import main

PV = {"entry": 100.0, "stop": 99.0, "tp1": 101.0, "tp2": 102.0, "quantity": 0.1}
# v2.0.0-p14：数量 0.1（每仓保证金 100×0.1/20=0.5U），6 个仓只用 3U，
# 保证金门不拦，第 7 个纯粹被 6 仓上限拦住。


def _open(main, i):
    return main._paper_open_from_webhook(
        {"signal_id": f"s{i}", "symbol": f"C{i}USDT", "direction": "LONG"}, PV)


class PaperCapTests(unittest.TestCase):
    def test_sixth_opens_seventh_rejected_and_recorded(self):
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(main, "PAPER_DB_PATH", os.path.join(d, "x.db")), \
             mock.patch.object(main, "_AI_CAPITAL_USDT", 10.0):
            main._paper_init()
            for i in range(6):
                self.assertTrue(_open(main, i)["opened"])
            res = _open(main, 6)
            self.assertFalse(res["opened"])
            self.assertIn("已满", res["reason"])
            self.assertIn("6/6", res["reason"])
            # 被拒的信号记进 paper_signals，面板能看到为什么没开
            with main._paper_connect() as conn:
                row = conn.execute(
                    "SELECT status, reason FROM paper_signals WHERE signal_id='s6'"
                ).fetchone()
                self.assertEqual(row["status"], "rejected")
                self.assertIn("已满", row["reason"])
                open_rows = conn.execute(
                    "SELECT COUNT(*) AS n FROM paper_positions WHERE status='OPEN'"
                ).fetchone()
            self.assertEqual(open_rows["n"], 6)

    def test_slot_frees_after_close(self):
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(main, "PAPER_DB_PATH", os.path.join(d, "x.db")), \
             mock.patch.object(main, "_AI_CAPITAL_USDT", 10.0):
            main._paper_init()
            for i in range(6):
                self.assertTrue(_open(main, i)["opened"])
            self.assertFalse(_open(main, 6)["opened"])
            # 平掉一个仓，空位腾出来，新信号又能开（换个 signal_id：
            # 被拒的 s6 已记进 paper_signals，重复 id 会被去重拦住）
            with main._paper_connect() as conn:
                conn.execute("UPDATE paper_positions SET status='CLOSED' WHERE id=1")
                conn.commit()
            res = main._paper_open_from_webhook(
                {"signal_id": "s6-retry", "symbol": "C6USDT", "direction": "LONG"}, PV)
            self.assertTrue(res["opened"], res)

    def test_lab_open_also_blocked_at_cap(self):
        # 策略竞赛走同一个开仓口子，满 6 仓同样被拒
        preview = {**PV, "ok": True, "reward_risk": 2.0, "risk_usdt": 0.4,
                   "nominal_usdt": 50.0, "notional_usdt": 50.0, "leverage": 10.0}
        # v2.0.0-p14：mock 预览保证金 50/10=5U；6 个仓已用 3U、可用 7U，
        # 5×1.05=5.25 ≤ 7 保证金门放行，第 7 个纯粹被 6 仓上限拦住。
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(main, "PAPER_DB_PATH", os.path.join(d, "x.db")), \
             mock.patch.object(main, "_AI_CAPITAL_USDT", 10.0), \
             mock.patch.object(main, "_risk_v2_preview", return_value=preview):
            main._paper_init()
            for i in range(6):
                self.assertTrue(_open(main, i)["opened"])
            sig = {"strategy": "momentum", "symbol": "NEWUSDT", "side": "LONG",
                   "bar": 123, "atr": 1.0, "reason": "test"}
            res = main._lab_open(sig, 100.0)
            self.assertFalse(res["opened"])
            self.assertIn("已满", res["reason"])

    def test_live_limit_unchanged(self):
        self.assertEqual(main.MAX_OPEN_POSITIONS, 5)
        self.assertEqual(main.MAX_PAPER_POSITIONS, 6)

    def test_version(self):
        self.assertEqual(main.VERSION, "2.0.0-p20")
        self.assertEqual(main.app.version, "2.0.0-p20")
        self.assertEqual(main.health()["version"], "2.0.0-p20")


if __name__ == "__main__":
    unittest.main()
