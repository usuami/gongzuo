"""v2.0.0-p23：纸面单笔止损金额上限（全部离线）。

用户 2026-12-11 决定：新单打到止损的亏损（含成本估计）不超过当前
纸面权益的 30%，超过自动缩仓。起因：p22 分档定仓只锁保证金，
低分档（10x）遇宽止损时一单止损可吃掉大半权益（STRK 单止损
距离 7.5%、名义 97.08U、止损金额约 7.31U ≈ 当时权益 79%）。
杠杆档位不变，现有持仓不动，只影响纸面新单。
"""
import os, sys, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
import main
import risk_engine

RULES_SMALL = {"instId": "ETH-USDT-SWAP", "ctVal": 0.01, "ctValCcy": "",
               "lotSz": 1.0, "minSz": 1.0, "tickSz": 0.01, "ctMult": 1.0}


class StopRiskCapHelperTests(unittest.TestCase):
    def test_wide_stop_cap_math(self):
        # 权益 10.2、止损距离 7.5%：上限名义 = 30%×10.2/(7.5%+成本)
        cap = risk_engine.stop_risk_cap_notional(10.2, 100.0, 7.5)
        self.assertAlmostEqual(
            cap, 0.30 * 10.2 / (0.075 + risk_engine.cost_rate()), places=6)
        # 按上限名义打到止损，亏损（含成本）恰为权益 30%
        self.assertAlmostEqual(
            cap * (0.075 + risk_engine.cost_rate()), 0.30 * 10.2, places=6)

    def test_invalid_inputs_return_none(self):
        for args in [(0, 100, 1), (-5, 100, 1), (10, 0, 1), (10, 100, 0)]:
            self.assertIsNone(risk_engine.stop_risk_cap_notional(*args), args)


class StopRiskCapPreviewTests(unittest.TestCase):
    def _preview(self, score, atr, free, equity_paper):
        state = {"equity": equity_paper, "capital": 15.0, "drawdown_pct": 0.0,
                 "losing_streak": 0, "day_pnl": 0.0, "open_risk": 0.0,
                 "open_risk_long": 0.0, "open_risk_short": 0.0,
                 "open_notional": 0.0, "open_count": 0,
                 "free_margin_usdt": free, "equity_paper_usdt": equity_paper}
        with mock.patch.object(main.market_router, "instrument_size_rules",
                               return_value=RULES_SMALL), \
             mock.patch.object(main, "_AI_CAPITAL_USDT", 15.0), \
             mock.patch.object(main, "_risk_state", return_value=state):
            return main._risk_v2_preview("ETHUSDT", "SHORT", 100.0, None,
                                         {"score": score,
                                          "indicators": {"atr": atr}})

    def test_wide_stop_low_score_shrinks(self):
        # 复刻 STRK 情形：60 分→10x、止损距离 7.5%（ATR 3.75×2）、
        # 可用保证金≈权益 10.2。p22 名义约 97U，p23 应缩到约 40U。
        pv = self._preview(score=60, atr=3.75, free=10.2, equity_paper=10.2)
        self.assertTrue(pv["ok"], pv)
        self.assertEqual(pv["leverage"], 10)
        self.assertTrue(pv["capped_by_stop_risk"])
        self.assertAlmostEqual(pv["stop_risk_cap_usdt"], 0.30 * 10.2, places=6)
        self.assertLess(pv["notional_usdt"], 45.0)
        # 打到止损的亏损（含成本估计）不超过权益 30%
        loss = pv["notional_usdt"] * (0.075 + risk_engine.cost_rate())
        self.assertLessEqual(loss, 0.30 * 10.2 + 1e-6)

    def test_narrow_stop_high_score_not_capped(self):
        # 90 分→50x、止损距离 0.4%（最小止损）：止损金额本就不超上限，
        # 名义仍按可用保证金放大，与 p22 一致。
        pv = self._preview(score=90, atr=0.2, free=5.0, equity_paper=5.13)
        self.assertTrue(pv["ok"], pv)
        self.assertEqual(pv["leverage"], 50)
        self.assertFalse(pv["capped_by_stop_risk"])
        self.assertAlmostEqual(pv["notional_usdt"], 50 * 5.0 / 1.05, delta=1.0)

    def test_version(self):
        self.assertEqual(main.VERSION, "2.0.0-p23")
        self.assertEqual(main.health()["version"], "2.0.0-p23")


if __name__ == "__main__":
    unittest.main()
