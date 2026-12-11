"""v2.0.0-p14：模拟盘逐仓保证金模式（全部离线）。

p13 之前模拟盘完全没有保证金概念：只算盈亏、不扣保证金，10U 本金能
开出 1343U 名义。p14 让模拟盘按 OKX 逐仓规则走：开仓锁定保证金
（名义 / 杠杆），可用保证金不足（×1.05 缓冲，实盘同款）就拒单；
最新价或 1m 影线碰到强平价就强制平仓（LIQUIDATED）。实盘代码不动。

注意一个诚实的前提：v2 预览按目标杠杆定名义（名义 = 目标杠杆 × 权益），
保证金 ≈ 权益本身；权益恰好等于本金的平账上，首单也会被 1.05 缓冲
拦住（10U 保证金 ×1.05=10.5 > 可用 10U）。这跟实盘一致——实盘
avail 通常大于 AI 额度所以能开；模拟盘权益高于本金（有浮盈）时同样
能开。见 LOCAL-TEST-2.0.0-p14.md。
"""
import json, math, os, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
import market_router
import risk_engine as risk
from test_v200_p1_webhook import main
# 只 import 模块，不把测试类引进本模块命名空间——否则 discover 会把
# PaperLadderTests/WickEngineTests 当成本文件的测试类再跑一遍（254 vs 234）。
# 下面用 p9mod.PaperLadderTests / p10mod.WickEngineTests 直接引用，不起别名。
import test_v200_p9 as p9mod
import test_v200_p10 as p10mod


def _pv(notional, leverage, qty, entry=100.0):
    return {"entry": entry, "stop": 99.0, "tp1": 101.0, "tp2": 102.0,
            "quantity": qty, "notional_usdt": notional, "leverage": leverage}


def _open(main, sid, sym, pv):
    return main._paper_open_from_webhook(
        {"signal_id": sid, "symbol": sym, "direction": "LONG"}, pv)


class _TempDB(unittest.TestCase):
    def _ctx(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._p1 = mock.patch.object(main, "PAPER_DB_PATH", os.path.join(self._tmp.name, "x.db"))
        self._p2 = mock.patch.object(main, "_AI_CAPITAL_USDT", 10.0)
        self._p1.start(); self._p2.start()
        main._paper_init()
        return self._tmp

    def tearDown(self):
        for attr in ("_p2", "_p1"):
            p = getattr(self, attr, None)
            if p is not None:
                p.stop()
        tmp = getattr(self, "_tmp", None)
        if tmp is not None:
            tmp.cleanup()


class MarginGateTests(_TempDB):
    def test_first_locks_margin_second_rejected(self):
        self._ctx()
        # 10U 本金：第一单保证金 95/10=9.5U，锁住；第二单同等规模，可用只剩 0.5U，被拒
        res = _open(main, "m1", "AUSDT", _pv(95.0, 10, 0.95))
        self.assertTrue(res["opened"], res)
        with main._paper_connect() as conn:
            row = conn.execute("SELECT preview_json FROM paper_positions").fetchone()
        self.assertAlmostEqual(json.loads(row["preview_json"])["locked_margin_usdt"], 9.5)
        res = _open(main, "m2", "BUSDT", _pv(95.0, 10, 0.95))
        self.assertFalse(res["opened"])
        self.assertIn("保证金不足", res["reason"])

    def test_buffer_boundary(self):
        self._ctx()
        # 可用 10U：需 9.6U 的单（9.6×1.05=10.08>10）被拒；满额保证金的单
        # （10×1.05=10.5>10）也被拒；需 9.5U 的单（9.975≤10）能开
        res = _open(main, "b96", "DUSDT", _pv(96.0, 10, 0.96))
        self.assertFalse(res["opened"])
        self.assertIn("保证金不足", res["reason"])
        res = _open(main, "b100", "CUSDT", _pv(100.0, 10, 1.0))
        self.assertFalse(res["opened"])
        self.assertIn("保证金不足", res["reason"])
        res = _open(main, "b95", "EUSDT", _pv(95.0, 10, 0.95))
        self.assertTrue(res["opened"], res)

    def test_close_frees_margin(self):
        self._ctx()
        self.assertTrue(_open(main, "c1", "FUSDT", _pv(95.0, 10, 0.95))["opened"])
        self.assertFalse(_open(main, "c2", "GUSDT", _pv(95.0, 10, 0.95))["opened"])
        with main._paper_connect() as conn:
            conn.execute("UPDATE paper_positions SET status='CLOSED' WHERE id=1")
            conn.commit()
        # 换个 signal_id 重试：被拒的 c2 已记进 paper_signals，重复 id 会被去重拦住
        res = _open(main, "c2-retry", "GUSDT", _pv(95.0, 10, 0.95))
        self.assertTrue(res["opened"], res)

    def test_floating_pnl_changes_free_margin(self):
        self._ctx()
        res = _open(main, "f1", "HUSDT", _pv(95.0, 10, 0.95))
        pid = res["position_id"]
        with main._paper_connect() as conn:
            _, _, free = main._paper_margin_status(conn)
        self.assertAlmostEqual(free, 0.5)
        # 浮盈 +0.95U：权益 10.95，可用 1.45
        with main._paper_connect() as conn:
            conn.execute("UPDATE paper_positions SET last_price=? WHERE id=?", (101.0, pid))
            conn.commit()
            _, _, free = main._paper_margin_status(conn)
        self.assertAlmostEqual(free, 1.45)
        # 浮亏 −0.95U：权益 9.05，可用 max(0, 9.05−9.5)=0
        with main._paper_connect() as conn:
            conn.execute("UPDATE paper_positions SET last_price=? WHERE id=?", (99.0, pid))
            conn.commit()
            _, _, free = main._paper_margin_status(conn)
        self.assertEqual(free, 0.0)

    def test_legacy_preview_without_notional_leverage(self):
        self._ctx()
        # 老仓：preview 没有 notional/leverage，按 entry×qty/20 锁保证金，不报错
        pv = {"entry": 100.0, "stop": 99.0, "tp1": 101.0, "tp2": 102.0, "quantity": 0.95}
        res = _open(main, "old1", "IUSDT", pv)
        self.assertTrue(res["opened"], res)
        with main._paper_connect() as conn:
            row = conn.execute("SELECT preview_json FROM paper_positions").fetchone()
        self.assertAlmostEqual(json.loads(row["preview_json"])["locked_margin_usdt"], 4.75)

    def test_paper_and_risk_margin_fields(self):
        self._ctx()
        self.assertTrue(_open(main, "s1", "JUSDT", _pv(95.0, 10, 0.95))["opened"])
        snap = main._paper_snapshot()
        self.assertAlmostEqual(snap["used_margin_usdt"], 9.5)
        self.assertAlmostEqual(snap["free_margin_usdt"], 0.5)
        self.assertAlmostEqual(snap["margin_used_pct"], 0.95)
        st = main.risk_status()
        self.assertTrue(st["ok"])
        self.assertAlmostEqual(st["state"]["used_margin_usdt"], 9.5)
        self.assertAlmostEqual(st["state"]["free_margin_usdt"], 0.5)
        self.assertAlmostEqual(st["state"]["margin_used_pct"], 0.95)

    def test_live_limit_unchanged(self):
        self.assertEqual(main.MAX_OPEN_POSITIONS, 5)
        self.assertEqual(main.MAX_PAPER_POSITIONS, 6)

    def test_version(self):
        self.assertEqual(main.VERSION, "2.0.0-p28")
        self.assertEqual(main.app.version, "2.0.0-p28")
        self.assertEqual(main.health()["version"], "2.0.0-p28")


class LiquidationFormulaTests(unittest.TestCase):
    def test_long_formula(self):
        # (100×1 − 10) / (1×0.995) = 90.4523
        self.assertAlmostEqual(risk.liquidation_price("LONG", 100.0, 1.0, 10.0, 0.005),
                               90.4523, places=3)

    def test_short_mirror(self):
        # (100×1 + 10) / (1×1.005) = 109.4527
        self.assertAlmostEqual(risk.liquidation_price("SHORT", 100.0, 1.0, 10.0, 0.005),
                               109.4527, places=3)

    def test_invalid_returns_none(self):
        self.assertIsNone(risk.liquidation_price("LONG", 100.0, 1.0, 0.0, 0.005))
        self.assertIsNone(risk.liquidation_price("LONG", 100.0, 0.0, 10.0, 0.005))
        self.assertIsNone(risk.liquidation_price("LONG", 0.0, 1.0, 10.0, 0.005))
        # 杠杆 ≤1：保证金 ≥ 名义，价格跌到 0 都不会爆仓
        self.assertIsNone(risk.liquidation_price("LONG", 100.0, 1.0, 100.0, 0.005))
        self.assertIsNone(risk.liquidation_price("LONG", 100.0, 1.0, 120.0, 0.005))

    def test_bigger_mmr_pushes_liquidation_further(self):
        base_long = risk.liquidation_price("LONG", 100.0, 1.0, 10.0, 0.005)
        far_long = risk.liquidation_price("LONG", 100.0, 1.0, 10.0, 0.01)
        self.assertGreater(far_long, base_long)  # 多头：强平价更高，离入场更远
        base_short = risk.liquidation_price("SHORT", 100.0, 1.0, 10.0, 0.005)
        far_short = risk.liquidation_price("SHORT", 100.0, 1.0, 10.0, 0.01)
        self.assertLess(far_short, base_short)  # 空头：强平价更低，离入场更远


class LiquidationEngineTests(unittest.TestCase):
    setUp, tearDown = p9mod.PaperLadderTests.setUp, p9mod.PaperLadderTests.tearDown
    _pos, _preview, _open_legacy = (p9mod.PaperLadderTests._pos,
                                    p9mod.PaperLadderTests._preview,
                                    p9mod.PaperLadderTests._open_legacy)
    _tick = p9mod.PaperLadderTests._tick

    def _exits(self, sid):
        with main._paper_connect() as conn:
            return [(r["event"], json.loads(r["detail_json"]))
                    for r in conn.execute(
                        "SELECT event, detail_json FROM paper_events WHERE signal_id=? "
                        "AND event IN ('STOP_LOSS','TRAILING_STOP','LIQUIDATED') ORDER BY rowid",
                        (sid,)).fetchall()]

    def test_price_touching_liquidation_closes_as_liquidated(self):
        # 老仓 entry 100 qty 10，无 notional/leverage：保证金 100×10/20=50U，
        # 多头强平价 (1000−50)/(10×0.995)=95.4774。止损 90 比强平价远，
        # 所以价格 95 打到强平价、没打到止损。
        self._open_legacy("liq-1", entry=100.0, stop=90.0, tp1=103.0, tp2=106.0, qty=10.0)
        self._tick(95.0)
        p = self._pos()
        self.assertEqual(p["status"], "CLOSED")
        exits = self._exits("liq-1")
        self.assertEqual(len(exits), 1)
        self.assertEqual(exits[0][0], "LIQUIDATED")
        self.assertAlmostEqual(exits[0][1]["exit_price"], 95.4774, places=3)
        # 强平价出场：毛利 (95.4774−100)×10=−45.2261，手续费约 0.9774
        self.assertAlmostEqual(p["realized_pnl"], -45.2261, places=3)
        self.assertAlmostEqual(p["fees_paid"], 0.9774, places=3)

    def test_stop_closer_than_liquidation_fires_first(self):
        # 止损 98 比强平价 95.4774 近：价格 95 先打止损，记 STOP_LOSS，不是强平
        self._open_legacy("liq-2", entry=100.0, stop=98.0, tp1=103.0, tp2=106.0, qty=10.0)
        self._tick(95.0)
        p = self._pos()
        self.assertEqual(p["status"], "CLOSED")
        self.assertEqual([e for e, _ in self._exits("liq-2")], ["STOP_LOSS"])


class LiquidationWickTests(unittest.TestCase):
    setUp, tearDown = p10mod.WickEngineTests.setUp, p10mod.WickEngineTests.tearDown
    _pos, _preview, _open_legacy = (p10mod.WickEngineTests._pos,
                                    p10mod.WickEngineTests._preview,
                                    p10mod.WickEngineTests._open_legacy)
    _bars, _tick = p10mod.WickEngineTests._bars, p10mod.WickEngineTests._tick

    def test_wick_touching_liquidation_closes_as_liquidated(self):
        # 最新价 96 没事，但 1m 影线最低 95.0 扫过强平价 95.4774
        self._open_legacy("liq-w1", entry=100.0, stop=90.0, tp1=103.0, tp2=106.0, qty=10.0)
        self._tick(96.0, self._bars((96.5, 95.0)))
        p = self._pos()
        self.assertEqual(p["status"], "CLOSED")
        with main._paper_connect() as conn:
            rows = [(r["event"], json.loads(r["detail_json"])["exit_price"])
                    for r in conn.execute(
                        "SELECT event, detail_json FROM paper_events WHERE signal_id='liq-w1' "
                        "AND event IN ('STOP_LOSS','LIQUIDATED') ORDER BY rowid").fetchall()]
        self.assertEqual([e for e, _ in rows], ["LIQUIDATED"])
        self.assertAlmostEqual(rows[0][1], 95.4774, places=3)


if __name__ == "__main__":
    unittest.main()
