"""v2.0.0-p29: light pink minimal theme (michill-style), data unchanged."""
import os, unittest
DASH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "dashboard.html")
class TestP28(unittest.TestCase):
    def test_light_pink_theme(self):
        html = open(DASH, encoding="utf-8").read()
        self.assertIn("p28: michill-style", html)
        self.assertIn("--bg:#fff7f8", html)
        self.assertIn('content="#fff7f8"', html)
if __name__ == "__main__":
    unittest.main()
