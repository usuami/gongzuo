"""v2.0.0-p22：纸面杠杆按评分分档（激进档，全部离线）。

用户 2026-12-11 决定（取代 p20 固定 20x）：有把握杠杆不限、没把握少点。
档位：≥85→50x、75~85→30x、65~75→20x、<65 或无评分→10x。
实验室固定 70 分 → 20x。只改纸面定仓；模拟盘/实盘不动。
"""
import os, sys, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
import main
import risk_engine

RULES_SMALL = {"instId": "ETH-USDT-SWAP", "ctVal": 0.01, "ctValCcy": "",
               "lotSz": 1.0, "minSz": 1.0, "tickSz": 0.01, "ctMult": 1.0}


class TierTests(unittest.TestCase):
    def test_boundaries(self):
        cases = [(100, 50.0), (85, 50.0), (84.9, 30.0), (75, 30.0),
                 (74.9, 20.0), (70, 20.0), (65, 20.0), (64.9, 10.0),
                 (60, 10.0), (0, 10.0), (None, 10.0)]
        for score, lev in cases:
            self.assertEqual(risk_engine.target_leverage(score), lev, score)

    def _preview(self, score, free=5.0):
        state = {"equity": 5.13, "capital": 10.0, "drawdown_pct": 48.7,
                 "losing_streak": 0, "day_pnl": 0.0, "open_risk": 0.0,
                 "open_risk_long": 0.0, "open_risk_short": 0.0,
                 "open_notional": 0.0, "open_count": 0,
                 "free_margin_usdt": free, "equity_paper_usdt": 5.13}
        with mock.patch.object(main.market_router, "instrument_size_rules",
                               return_value=RULES_SMALL), \
             mock.patch.object(main, "_AI_CAPITAL_USDT", 10.0), \
             mock.patch.object(main, "_risk_state", return_value=state):
            return main._risk_v2_preview("ETHUSDT", "SHORT", 100.0, None,
                                         {"score": score, "indicators": {"atr": 0.5}})

    def test_high_score_50x_nominal_from_free_margin(self):
        pv = self._preview(90)
        self.assertTrue(pv["ok"], pv)
        self.assertEqual(pv["leverage"], 50)
        # v2.0.0-p32：止损距离 1% 时单笔止损上限（权益 30%）先于
        # 可用保证金上限生效，名义约 0.3×5.13/(1%+成本) ≈ 144U，
        # 小于 p22 的 50×5/1.05 ≈ 238U；档位杠杆本身不变。
        self.assertTrue(pv["capped_by_stop_risk"])
        self.assertAlmostEqual(
            pv["notional_usdt"],
            0.30 * 5.13 / (0.01 + risk_engine.cost_rate()), delta=1.0)
        # 锁的保证金与低倍档相同：名义/杠杆 × 1.05 ≤ 可用
        self.assertLessEqual(pv["notional_usdt"] / 50 * main.MARGIN_BUFFER, 5.0 + 1e-9)

    def test_lab_score_70_is_20x(self):
        pv = self._preview(70)
        self.assertTrue(pv["ok"], pv)
        self.assertEqual(pv["leverage"], 20)
        self.assertAlmostEqual(pv["notional_usdt"], 20 * 5.0 / 1.05, delta=1.0)

    def test_version(self):
        self.assertEqual(main.VERSION, "2.0.0-p32")
        self.assertEqual(main.health()["version"], "2.0.0-p32")


if __name__ == "__main__":
    unittest.main()
