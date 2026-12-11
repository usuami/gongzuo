"""v2.0.0-p24: dashboard tabbed layout, positions first (UI only)."""
import os, re, unittest

DASH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "dashboard.html")

class TestP24DashboardTabs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = open(DASH, encoding="utf-8").read()

    def test_positions_tab_default_with_paper_and_live(self):
        self.assertIn("positions:{label:'持仓'", self.html)
        self.assertIn("'模拟盘账本','实盘持仓'", self.html)
        self.assertIn("sessionStorage.getItem('nqTab')||'positions'", self.html)

    def test_every_panel_assigned_to_a_tab(self):
        heads = re.findall(r"<h3>(.*?)</h3>", self.html)
        self.assertEqual(len(heads), 20)
        for h in heads:
            self.assertIn(f"'{h}'", self.html, h)

    def test_mobile_bottom_tabbar_and_compact(self):
        self.assertIn("env(safe-area-inset-bottom)", self.html)
        self.assertIn(".hero,.notice{display:none!important}", self.html)

if __name__ == "__main__":
    unittest.main()
