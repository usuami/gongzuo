"""v2.0.0-p21：模拟盘（demo）和纸面一样门槛（全部离线）。

用户 2026-12-11 决定。webhook 的 v2 评分门（评分>=60、同向、硬否决、
流动性）本来就在模式分支之前，纸面与模拟盘共用同一套；模拟盘额外多
一道晋级批准检查（策略须为已批准候选），而晋级在当前历史下不可能通过，
等于模拟盘永远开不了单。p21 起 demo 模式不查晋级批准，live 照旧。
"""
import os, sys, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
import main


def _states(status):
    return {"workbench": {"status": status}}


class DemoGateParityTests(unittest.TestCase):
    def _problem(self, mode, status="PAUSED", env=None):
        with mock.patch.object(main, "_TRADE_MODE", mode), \
             mock.patch.object(main, "_strategy_states", return_value=_states(status)), \
             mock.patch.dict(os.environ, env or {}, clear=False):
            if env is None:
                os.environ.pop("LIVE_REQUIRE_APPROVED", None)
            return main._live_promotion_problem("workbench")

    def test_demo_skips_promotion_even_when_paused(self):
        self.assertIsNone(self._problem("demo", "PAUSED"))
        self.assertIsNone(self._problem("demo", "ACTIVE"))

    def test_live_still_requires_approved_candidate(self):
        self.assertIn("不是已批准", self._problem("live", "ACTIVE"))
        self.assertIn("不是已批准", self._problem("live", "PAUSED"))
        self.assertIsNone(self._problem("live", "LIVE_CANDIDATE"))

    def test_paper_mode_function_unchanged(self):
        # 纸面路径根本不调用晋级检查；函数本身在非 demo 模式行为不变
        self.assertIn("不是已批准", self._problem("paper", "ACTIVE"))

    def test_env_override_still_works_in_live(self):
        self.assertIsNone(self._problem("live", "PAUSED",
                                        env={"LIVE_REQUIRE_APPROVED": "false"}))

    def test_version(self):
        self.assertEqual(main.VERSION, "2.0.0-p21")
        self.assertEqual(main.health()["version"], "2.0.0-p21")


if __name__ == "__main__":
    unittest.main()
