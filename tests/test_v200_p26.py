"""v2.0.0-p32: tab panels stay in DOM so loaders can write into hidden tabs."""
import os, unittest

DASH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "dashboard.html")

class TestP26(unittest.TestCase):
    def test_panels_not_detached(self):
        html = open(DASH, encoding="utf-8").read()
        self.assertNotIn("box.innerHTML='';", html)
        self.assertIn("pn.style.display=visible.has(h)?'':'none'", html)

if __name__ == "__main__":
    unittest.main()
