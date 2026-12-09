"""v1.9.5 regression tests: dashboard panel must show the live rules.

The "AI 可用资金" panel in dashboard.html had hardcoded stale values
(1% risk, 5x leverage, 1 max position) while the live paper engine runs
4% risk, 20x leverage cap, 5 max positions. These tests pin the panel
text and the version strings to the live rules so a future package
cannot silently reintroduce the mismatch.

v2.0.0-p7：4%/20x/5 个现在是实盘规则，面板上标明“（实盘）”，另加一
行说明模拟盘不设仓位/杠杆上限；引擎常数仍是实盘上限。
"""
import os, sys, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import main

DASHBOARD = os.path.join(os.path.dirname(os.path.dirname(__file__)), "dashboard.html")


class V195Tests(unittest.TestCase):
    def test_version_strings_are_consistent(self):
        # v2.0 起版本号统一来自 main.VERSION，不再在测试里写死旧版本
        self.assertEqual(main.app.version, main.VERSION)
        self.assertEqual(main.health()["version"], main.VERSION)

    def test_dashboard_panel_matches_live_rules(self):
        with open(DASHBOARD, encoding="utf-8") as f:
            html = f.read()
        # Panel risk lines (the values the user sees on the dashboard).
        # v2.0.0-p7：这三行是实盘规则，面板上标明“（实盘）”。
        self.assertIn("<span>单笔风险比例（实盘）</span><strong>4%</strong>", html)
        self.assertIn("<span>最大杠杆（实盘）</span><strong>20x</strong>", html)
        self.assertIn("<span>最大同时持仓（实盘）</span><strong>5 个</strong>", html)
        # v2.0.0-p13：模拟盘最多同时 6 个仓（p7 时不设上限）。
        self.assertIn("<span>模拟盘</span><strong>最多 6 个仓，杠杆不设上限</strong>", html)
        # Hint text under the capital panel.
        self.assertIn("实盘 20x 杠杆上限约束", html)
        self.assertIn("模拟盘最多 6 个仓、杠杆不设上限", html)
        # Stale values must be gone from the panel.
        self.assertNotIn("<span>单笔风险比例</span><strong>1%</strong>", html)
        self.assertNotIn("<span>最大杠杆</span><strong>5x</strong>", html)
        self.assertNotIn("<span>最大同时持仓</span><strong>1 个</strong>", html)
        self.assertNotIn("5x 杠杆上限约束", html)

    def test_live_rules_constants_match_panel(self):
        # The engine constants the panel now claims.
        self.assertEqual(main.MAX_LEVERAGE, 20)
        self.assertEqual(main.RISK_PER_TRADE, 0.04)
        self.assertEqual(main.MAX_OPEN_POSITIONS, 5)


if __name__ == "__main__":
    unittest.main()
