"""v2.0.0-p20：纸面新单全部 20x、名义按可用保证金放大（全部离线）。

用户 2026-12-11 决定：爱用杠杆一点，可以开单少，但一单要吃得多。
- target_leverage 不再按评分分档，纸面新单（实验室 + 工作台）全部 20x；
- 名义上限 = 20x × 可用保证金 / 1.05，保证金门保留且必然能过；
- preview 杠杆记目标杠杆，保证金 = 名义/20 与强平价一致；
- 实盘仍按风险预算算仓、5 仓 / 20x 上限，不受影响。
"""
import os, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
import main
import risk_engine

RULES_SMALL = {"instId": "ETH-USDT-SWAP", "ctVal": 0.01, "ctValCcy": "",
               "lotSz": 1.0, "minSz": 1.0, "tickSz": 0.01, "ctMult": 1.0}


def base_state(**over):
    state = {"equity": 44.6, "capital": 50.0, "drawdown_pct": 0.0, "losing_streak": 0,
             "day_pnl": 0.0, "open_risk": 0.0, "open_risk_long": 0.0,
             "open_risk_short": 0.0, "open_notional": 0.0, "open_count": 6}
    state.update(over)
    return state


class FreeMarginSizingTests(unittest.TestCase):
    def _preview(self, state, score=60):
        with mock.patch.object(main.market_router, "instrument_size_rules",
                               return_value=RULES_SMALL), \
             mock.patch.object(main, "_AI_CAPITAL_USDT", 50.0), \
             mock.patch.object(main, "_risk_state", return_value=state):
            return main._risk_v2_preview("ETHUSDT", "SHORT", 100.0, None,
                                         {"score": score, "indicators": {"atr": 0.5}})

    def test_nominal_capped_by_free_margin(self):
        # 权益 44.6、可用保证金只剩 5.43（2026-12-11 下午实况）：
        # p22 起 60 分为 10x 档，名义 = 10 × 5.43 / 1.05 ≈ 51.7
        pv = self._preview(base_state(free_margin_usdt=5.43))
        self.assertTrue(pv["ok"], pv)
        self.assertEqual(pv["leverage"], 10)
        self.assertAlmostEqual(pv["notional_usdt"], 10 * 5.43 / 1.05, delta=1.0)
        margin = pv["notional_usdt"] / pv["leverage"]
        self.assertLessEqual(margin * main.MARGIN_BUFFER, 5.43 + 1e-9)

    def test_low_score_10x_since_p22(self):
        pv = self._preview(base_state(free_margin_usdt=44.6), score=60)
        self.assertTrue(pv["ok"], pv)
        self.assertEqual(pv["leverage"], 10)
        # 名义受可用保证金上限约束：10 × 44.6 / 1.05 ≈ 424.8 < 10 × 权益
        self.assertAlmostEqual(pv["notional_usdt"], 10 * 44.6 / 1.05, delta=1.0)

    def test_no_free_margin_key_keeps_old_sizing(self):
        # 老调用方/夹具没有 free_margin_usdt 时不加可用保证金上限
        pv = self._preview(base_state())
        self.assertTrue(pv["ok"], pv)
        self.assertAlmostEqual(pv["notional_usdt"], 10 * 44.6, delta=1.0)


class FlatBookOpenTests(unittest.TestCase):
    def test_flat_book_opens_and_second_shrinks(self):
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(main, "PAPER_DB_PATH", os.path.join(d, "x.db")), \
             mock.patch.object(main, "_AI_CAPITAL_USDT", 50.0), \
             mock.patch.object(main.market_router, "instrument_size_rules",
                               return_value=RULES_SMALL):
            main._paper_init()
            # 空仓：权益=可用=50，60 分 10x 档名义 = 10 × 50 / 1.05 ≈ 476.2，保证金门能过
            pv = main._risk_v2_preview("ETHUSDT", "SHORT", 100.0, None,
                                       {"score": 60, "indicators": {"atr": 0.5}})
            self.assertTrue(pv["ok"], pv)
            self.assertEqual(pv["leverage"], 10)
            self.assertAlmostEqual(pv["notional_usdt"], 10 * 50 / 1.05, delta=1.0)
            res = main._paper_open_from_webhook(
                {"signal_id": "p20-a", "symbol": "ETHUSDT", "direction": "SHORT"}, pv)
            self.assertTrue(res["opened"], res)
            # 第二单按剩余可用保证金（约 2.4U）缩小：名义约 23U
            pv2 = main._risk_v2_preview("BTCUSDT", "SHORT", 100.0, None,
                                        {"score": 60, "indicators": {"atr": 0.5}})
            self.assertTrue(pv2["ok"], pv2)
            self.assertLess(pv2["notional_usdt"], 60.0)
            self.assertEqual(pv2["leverage"], 10)


class VersionTests(unittest.TestCase):
    def test_version_is_2_0_0_p20(self):
        self.assertEqual(main.VERSION, "2.0.0-p23")
        self.assertEqual(main.health()["version"], "2.0.0-p23")


if __name__ == "__main__":
    unittest.main()
