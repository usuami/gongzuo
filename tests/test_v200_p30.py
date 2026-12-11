"""v2.0.0-p32: per-position floating PnL on dashboard."""
import os, unittest
DASH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "dashboard.html")
class TestP30(unittest.TestCase):
    def test_per_position_pnl(self):
        html = open(DASH, encoding="utf-8").read()
        self.assertIn("目前盈利 +", html)
        self.assertIn("目前亏损 ", html)
if __name__ == "__main__":
    unittest.main()
