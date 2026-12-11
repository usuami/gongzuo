"""v2.0.0-p25: nav on top + ai_capital persisted in DB."""
import os, unittest
import main

DASH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "dashboard.html")

class TestP25(unittest.TestCase):
    def test_nav_sticky_top_not_bottom(self):
        html = open(DASH, encoding="utf-8").read()
        self.assertNotIn("position:fixed;left:10px", html)
        self.assertIn(".nav{position:sticky;top:8px", html)

    def test_ai_capital_persist_roundtrip(self):
        old = main._AI_CAPITAL_USDT
        try:
            main._AI_CAPITAL_USDT = 22.21
            main._persist_ai_capital()
            main._AI_CAPITAL_USDT = 10.0
            main._load_ai_capital()
            self.assertEqual(main._AI_CAPITAL_USDT, 22.21)
        finally:
            main._AI_CAPITAL_USDT = old
            main._persist_ai_capital()

if __name__ == "__main__":
    unittest.main()
