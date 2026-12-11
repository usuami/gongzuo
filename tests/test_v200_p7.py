"""v2.0.0-p7：模拟盘不设仓位/杠杆上限，实盘仍是 5 仓 / 20x（全部离线）。

用户要求：模拟不限制仓位和杠杆，看准了（评分高）直接上 20 倍；
切换到实盘还是 5 个仓位、20 倍杠杆上限。
"""
import os, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
import main
import backtest_v2 as bt
import risk_engine

RULES = {"instId": "ETH-USDT-SWAP", "ctVal": 0.1, "ctValCcy": "ETH",
         "lotSz": 1.0, "minSz": 1.0, "tickSz": 0.01, "ctMult": 1.0}


def hostile_state() -> dict:
    """回撤 25%（超过 20% 停止线）、当日已亏 10 USDT、已开风险占满 12% 组合上限。"""
    return {"equity": 10.0, "capital": 10.0, "drawdown_pct": 25.0, "losing_streak": 4,
            "day_pnl": -10.0, "open_risk": 1.2, "open_risk_long": 0.8,
            "open_risk_short": 0.4, "open_notional": 190.0, "open_count": 6}


class TargetLeverageTests(unittest.TestCase):
    def test_score_bands(self):
        # v2.0.0-p22：按评分分档（激进档），取代 p20 固定 20x
        for score, lev in ((100, 50.0), (85, 50.0), (84, 30.0), (75, 30.0),
                           (74, 20.0), (70, 20.0), (65, 20.0), (64, 10.0),
                           (60, 10.0), (None, 10.0)):
            self.assertEqual(risk_engine.target_leverage(score), lev)

    def test_unlimited_budget_ignores_halts_and_caps(self):
        b = risk_engine.risk_budget(hostile_state(), "LONG", 85, 1.0, 0.04, 20, unlimited=True)
        self.assertTrue(b["ok"], b)
        self.assertEqual(b["max_notional"], float("inf"))
        self.assertFalse(b["capped_by_portfolio"])

    def test_limited_budget_still_rejects_same_state(self):
        b = risk_engine.risk_budget(hostile_state(), "LONG", 85, 1.0, 0.04, 20)
        self.assertFalse(b["ok"])
        self.assertIn("回撤", b["reason"])


class PreviewTests(unittest.TestCase):
    def _preview(self, **kw):
        payload = {"symbol": "ETHUSDT", "side": "LONG", "entry": 100.0, "stop": 99.0,
                   "tp1": 101.0, "tp2": 103.0, "equity_usdt": 10.0}
        with mock.patch.object(main.market_router, "instrument_size_rules", return_value=RULES), \
             mock.patch.object(main, "_AI_CAPITAL_USDT", 10.0):
            return main._build_order_preview(payload, **kw)

    def test_target_leverage_20x(self):
        pv = self._preview(target_leverage=20.0, enforce_leverage_cap=False)
        self.assertTrue(pv["ok"], pv)
        self.assertAlmostEqual(pv["notional_usdt"], 200.0, delta=1.0)
        self.assertEqual(pv["leverage"], 20)
        # 20x 配 1% 止损：单笔风险约 2 USDT（本金的 20%），不再是 4% 预算
        self.assertGreater(pv["risk_usdt"], 1.0)

    def test_target_leverage_above_cap_allowed_in_paper(self):
        pv = self._preview(target_leverage=25.0, enforce_leverage_cap=False)
        self.assertTrue(pv["ok"], pv)
        self.assertGreaterEqual(pv["leverage"], 25)

    def test_same_target_rejected_when_cap_enforced(self):
        pv = self._preview(target_leverage=25.0, enforce_leverage_cap=True)
        self.assertFalse(pv["ok"])
        self.assertIn("超过上限", pv["reason"])

    def test_risk_based_default_still_caps_at_20x(self):
        # 不给目标杠杆时走老路：0.1% 止损下 4% 预算会算出 40x，必须拒绝
        with mock.patch.object(main.market_router, "instrument_size_rules", return_value=RULES), \
             mock.patch.object(main, "_AI_CAPITAL_USDT", 10.0):
            pv = main._build_order_preview({"symbol": "ETHUSDT", "side": "LONG", "entry": 100.0,
                                            "stop": 99.9, "tp1": 100.1, "tp2": 100.2,
                                            "equity_usdt": 10.0})
        self.assertFalse(pv["ok"])
        self.assertIn("超过上限", pv["reason"])


class RiskV2PreviewTests(unittest.TestCase):
    # ctVal 0.01：低分信号的名义价值小（约 17 USDT），也要能拆出 TP1 半仓
    RULES_SMALL = {"instId": "ETH-USDT-SWAP", "ctVal": 0.01, "ctValCcy": "ETH",
                   "lotSz": 1.0, "minSz": 1.0, "tickSz": 0.01, "ctMult": 1.0}

    def _preview(self, score):
        state = {"equity": 10.0, "capital": 10.0, "drawdown_pct": 0.0, "losing_streak": 0,
                 "day_pnl": 0.0, "open_risk": 0.0, "open_risk_long": 0.0,
                 "open_risk_short": 0.0, "open_notional": 0.0, "open_count": 0}
        with mock.patch.object(main.market_router, "instrument_size_rules",
                              return_value=self.RULES_SMALL), \
             mock.patch.object(main, "_AI_CAPITAL_USDT", 10.0), \
             mock.patch.object(main, "_risk_state", return_value=state):
            return main._risk_v2_preview("ETHUSDT", "LONG", 100.0, None,
                                         {"score": score, "indicators": {"atr": 0.5}})

    def test_score_85_targets_50x(self):
        # v2.0.0-p22：≥85 分 50x 档
        pv = self._preview(85)
        self.assertTrue(pv["ok"], pv)
        self.assertEqual(pv["leverage"], 50)

    def test_score_75_targets_30x(self):
        # v2.0.0-p22：75~85 分 30x 档
        pv = self._preview(75)
        self.assertTrue(pv["ok"], pv)
        self.assertEqual(pv["leverage"], 30)

    def test_score_60_targets_10x(self):
        # v2.0.0-p22：<65 分 10x 档，名义 = 10 × 权益 10 = 100
        pv = self._preview(60)
        self.assertTrue(pv["ok"], pv)
        self.assertEqual(pv["leverage"], 10)
        self.assertAlmostEqual(pv["notional_usdt"], 100.0, delta=1.0)


class PaperOpenTests(unittest.TestCase):
    def test_seventh_paper_position_rejected(self):
        # v2.0.0-p13：模拟盘最多同时 6 个仓，第 7 个新信号被拒（p7 时第 7 个能开）。
        # v2.0.0-p14：夹具数量 0.1（每仓保证金 100×0.1/20=0.5U），6 个仓
        # 只用 3U，保证金门不拦，第 7 个纯粹被 6 仓上限拦住。
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(main, "PAPER_DB_PATH", os.path.join(d, "x.db")), \
             mock.patch.object(main, "_AI_CAPITAL_USDT", 10.0):
            main._paper_init()
            for i in range(6):
                res = main._paper_open_from_webhook(
                    {"signal_id": f"s{i}", "symbol": f"C{i}USDT", "direction": "LONG"},
                    {"entry": 100.0, "stop": 99.0, "tp1": 101.0, "tp2": 102.0,
                     "quantity": 0.1})
                self.assertTrue(res["opened"], res)
            res = main._paper_open_from_webhook(
                {"signal_id": "s6", "symbol": "C6USDT", "direction": "LONG"},
                {"entry": 100.0, "stop": 99.0, "tp1": 101.0, "tp2": 102.0, "quantity": 0.1})
            self.assertFalse(res["opened"], res)
            self.assertIn("已满", res["reason"])
            self.assertIn("6", res["reason"])
            # 上限只拦新开单，已有 6 个仓一个没少
            with main._paper_connect() as conn:
                rows = conn.execute("SELECT status FROM paper_positions").fetchall()
            self.assertEqual(len(rows), 6)
            self.assertTrue(all(r["status"] == "OPEN" for r in rows))

    def test_same_symbol_still_rejected(self):
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(main, "PAPER_DB_PATH", os.path.join(d, "x.db")), \
             mock.patch.object(main, "_AI_CAPITAL_USDT", 10.0):
            main._paper_init()
            pv = {"entry": 100.0, "stop": 99.0, "tp1": 101.0, "tp2": 102.0, "quantity": 1.0}
            self.assertTrue(main._paper_open_from_webhook(
                {"signal_id": "a", "symbol": "ETHUSDT", "direction": "LONG"}, pv)["opened"])
            res = main._paper_open_from_webhook(
                {"signal_id": "b", "symbol": "ETHUSDT", "direction": "SHORT"}, pv)
            self.assertFalse(res["opened"])
            self.assertIn("已有模拟仓", res["reason"])


class WebhookV1PaperTests(unittest.TestCase):
    def _check(self, paper):
        trend = {"btc_cooperates": True,
                 "markets": {"ETHUSDT": {"aligned": True, "direction": "LONG",
                                         "h1": {"last": 100.0}}}}
        swing = {"ok": True, "stop": 99.9, "tp1": 100.1, "tp2": 100.2, "reward_risk": 2.0}
        with mock.patch.object(main.market_router, "instrument_size_rules", return_value=RULES), \
             mock.patch.object(main, "_AI_CAPITAL_USDT", 10.0), \
             mock.patch.object(main, "_swing_levels", return_value=swing):
            return main._validate_webhook_signal(
                {"symbol": "ETHUSDT", "direction": "long", "price": 100.0}, trend,
                risk_v2=False, paper=paper)

    def test_paper_v1_path_has_no_leverage_cap(self):
        # 0.1% 止损 + 4% 预算 = 40x；模拟盘不拒绝，实盘拒绝
        self.assertTrue(self._check(paper=True)["ok"])
        res = self._check(paper=False)
        self.assertFalse(res["ok"])
        self.assertIn("超过上限", res["reason"])


class BacktestPaperTests(unittest.TestCase):
    def test_size_position_target_leverage(self):
        qty = bt.size_position(100.0, 99.0, 10.0, 0.4, float("inf"), None, target_leverage=20.0)
        self.assertIsNotNone(qty)
        self.assertAlmostEqual(qty[0] * 100.0, 200.0, delta=1.0)
        # 不给目标杠杆时走老路：0.05% 止损下 4% 预算会算出约 21x，必须拒绝
        self.assertIsNone(bt.size_position(100.0, 99.95, 10.0, 0.4, float("inf"), None))

    def test_simulate_opens_more_than_five_positions(self):
        syms = [f"C{i}USDT" for i in range(6)]
        t0 = 1_700_000_000_000
        data = {}
        for s in syms:
            bars = [{"time": t0 + i * 3_600_000, "open": 100.0, "high": 101.0,
                     "low": 99.0, "close": 100.0} for i in range(10)]
            data[s] = {"h1": bars, "h4": bars, "funding": [], "rules": None, "trade": True}
        signals = {t0 + 3_600_000: [{"symbol": s, "direction": "LONG", "score": 85.0,
                                      "atr": 0.5} for s in syms]}
        res = bt.simulate(data, signals, t0, t0 + 10 * 3_600_000, 10.0, 60.0)
        self.assertEqual(res["trades"], 6, res)
        self.assertEqual(res["rejected_risk"], 0, res)

    def test_version_is_2_0_0_p8(self):
        self.assertEqual(main.VERSION, "2.0.0-p29")
        self.assertEqual(main.health()["version"], "2.0.0-p29")


if __name__ == "__main__":
    unittest.main()
