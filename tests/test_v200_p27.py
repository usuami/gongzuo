"""v2.0.0-p30: compact header and settings controls."""
import os, unittest
DASH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "dashboard.html")
class TestP27(unittest.TestCase):
    def test_compact_header(self):
        html = open(DASH, encoding="utf-8").read()
        self.assertIn("p27: compact header", html)
        self.assertIn("#presets{display:grid!important;grid-template-columns:repeat(3,1fr)", html)
if __name__ == "__main__":
    unittest.main()
