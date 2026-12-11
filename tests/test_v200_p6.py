"""v2.0.0-p6：策略触发率均衡回归测试（全部离线，固定种子合成数据）。

p5 的教训：四个策略在合成数据上的触发次数极不均（震荡反转每 2000 根
K 线只触发 0~1 次），而形状测试只断言了触发最多的两个策略，导致问题
没被测试发现。本文件把四个策略的触发率分布钉死：每个策略在固定种子
数据上都必须触发，且震荡反转的触发数不得低于趋势突破的三分之一；
同时没有任何策略可以在超过 25% 的已评估 K 线上触发（防止放宽阈值
放过头、策略变成“天天开单”）。
"""
import os, sys, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
import main
import strategies
import strategy_backtest
from test_v200_p3 import series

# 固定种子、固定币对；触发数是确定性的（build_signals 只看已收盘 K 线）。
CASES = [
    ({"BTCUSDT": series(2000, 1), "AAAUSDT": series(2000, 11)}, "seed1/11"),
    ({"BTCUSDT": series(2000, 2), "AAAUSDT": series(2000, 12)}, "seed2/12"),
    ({"BTCUSDT": series(2000, 3), "AAAUSDT": series(2000, 13)}, "seed3/13"),
]


class TriggerBalanceTests(unittest.TestCase):
    def test_every_strategy_fires_on_every_seed(self):
        for data, label in CASES:
            sigs = strategy_backtest.build_signals(data)
            fired = {n: sum(len(v) for v in per.values()) for n, per in sigs.items()}
            for name in strategies.RULES:
                self.assertGreater(fired[name], 0, f"{label} {name} 0 次：{fired}")
            # 震荡反转不得比趋势突破少太多（p5 时是 1~3 vs 21~28，差了一个数量级）
            self.assertGreaterEqual(
                fired["range_reversal"], fired["trend_breakout"] / 3,
                f"{label} 震荡反转仍远少于趋势突破：{fired}")

    def test_no_strategy_fires_on_a_quarter_of_bars(self):
        for data, label in CASES:
            sigs = strategy_backtest.build_signals(data)
            bars = sum(len(d["h1"]) - 99 for d in data.values())
            fired = {n: sum(len(v) for v in per.values()) for n, per in sigs.items()}
            for name, count in fired.items():
                self.assertLess(count, bars * 0.25,
                                f"{label} {name} 触发 {count}/{bars} 根，过于频繁：{fired}")

    def test_version_is_2_0_0_p8(self):
        self.assertEqual(main.VERSION, "2.0.0-p21")
        self.assertEqual(main.app.version, "2.0.0-p21")
        self.assertEqual(main.health()["version"], "2.0.0-p21")


if __name__ == "__main__":
    unittest.main()
