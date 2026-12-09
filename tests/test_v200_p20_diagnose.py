"""诊断工具测试（离线，合成数据）。"""
import os, sys, tempfile, time, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
import backtest_v2 as bt
from test_v200_p3 import series, T0, H1


def trend_data(n=100, up=True):
    h1 = [{"time": T0 + i * H1, "open": 100 * (1.001 ** i), "high": 101 * (1.001 ** i), "low": 99 * (1.001 ** i),
           "close": 100 * (1.001 ** (i + 1)), "volume": 1} for i in range(n)]
    return {"BTCUSDT": {"h1": h1 if up else h1[::-1], "h4": [], "funding": [], "rules": None}}


class DiagnoseTests(unittest.TestCase):
    def test_forward_returns_sign_flip_and_thinning(self):
        d = trend_data()
        sig = {T0 + i * H1: [{"symbol": "BTCUSDT", "direction": "LONG", "score": 85, "atr": 1.0}] for i in range(10, 60)}
        real, flip = bt.forward_returns(d, sig), bt.forward_returns(d, sig, flip=True)
        r, f = real["by_horizon"]["4h"]["全部"], flip["by_horizon"]["4h"]["全部"]
        self.assertGreater(r["mean_pct"], 0)          # 持续上涨，做多为正
        self.assertLess(f["mean_pct"], 0)
        self.assertAlmostEqual(r["mean_pct"] + f["mean_pct"], -2 * real["round_trip_cost_pct"], places=3)
        self.assertEqual(r["n"], 13)                  # 50 个信号按 4h 持有期去重
        self.assertIn("≥80", real["by_horizon"]["4h"])

    def test_diagnose_end_to_end(self):
        data = {"BTCUSDT": series(2000, 1), "AAAUSDT": series(2000, 2)}
        r = bt.diagnose(data, 1000.0, seeds=3)
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(r["random"]["runs"]), 3)
        self.assertTrue(r["conclusions"])
        self.assertIn("12h", r["forward"]["real"]["by_horizon"])

    def test_endpoint_auth_and_report_roundtrip(self):
        import main
        os.environ.pop("NEXUS_ADMIN_TOKEN", None)
        self.assertEqual(main.backtest_diagnose(None).status_code, 503)
        with mock.patch.dict(os.environ, {"NEXUS_ADMIN_TOKEN": "t"}), tempfile.TemporaryDirectory() as d, \
             mock.patch.object(main, "PAPER_DB_PATH", os.path.join(d, "x.db")), \
             mock.patch.object(bt, "diagnose_live", return_value={"ok": True, "marker": 3}):
            self.assertEqual(main.backtest_diagnose("bad").status_code, 401)
            self.assertTrue(main.backtest_diagnose("t")["started"])
            for _ in range(100):
                if not main._BACKTEST["running"]:
                    break
                time.sleep(0.02)
            main._BACKTEST.pop("diagnose", None)
            self.assertEqual(main.backtest_diagnose_report()["report"]["marker"], 3)


if __name__ == "__main__":
    unittest.main()
