"""v1.9.5 regression tests: dashboard panel must show the live rules.

The "AI 可用资金" panel in dashboard.html had hardcoded stale values
(1% risk, 5x leverage, 1 max position) while the live paper engine runs
4% risk, 20x leverage cap, 5 max positions. These tests pin the panel
text and the version strings to the live rules so a future package
cannot silently reintroduce the mismatch.
"""
import os, sys, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import main

DASHBOARD = os.path.join(os.path.dirname(os.path.dirname(__file__)), "dashboard.html")


class V195Tests(unittest.TestCase):
    def test_version_strings_are_1_9_5(self):
        self.assertEqual(main.app.version, "1.9.5")
        self.assertEqual(main.health()["version"], "1.9.5")

    def test_dashboard_panel_matches_live_rules(self):
        with open(DASHBOARD, encoding="utf-8") as f:
            html = f.read()
        # Panel risk lines (the values the user sees on the dashboard).
        self.assertIn("<span>单笔风险比例</span><strong>4%</strong>", html)
        self.assertIn("<span>最大杠杆</span><strong>20x</strong>", html)
        self.assertIn("<span>最大同时持仓</span><strong>5 个</strong>", html)
        # Hint text under the capital panel.
        self.assertIn("20x 杠杆上限约束", html)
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
