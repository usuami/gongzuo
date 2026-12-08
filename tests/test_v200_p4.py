"""v2.0 阶段 4：复盘测试（离线）。"""
import json, os, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
import backtest_v2 as bt
import main, market_router
import review_engine as rv
from test_v200_p3 import series

NOW = {"SIGNAL_MIN_SCORE": 60.0, "ATR_STOP_MULT": 2.0, "TRAIL_ATR_MULT": 2.0}


def rec(r, score=65, tags=(), i=0):
    return {"signal_id": str(i), "symbol": "AAAUSDT", "side": "LONG", "net": r, "r": r, "score": score,
            "tp1": False, "hours": 5, "mfe_r": 0.5, "mae_r": 1, "tags": list(tags), "weak_dims": [],
            "params": None, "closed_at": str(i)}


class ReviewTests(unittest.TestCase):
    def test_small_sample_gives_no_advice(self):
        r = rv.review([rec(-1, tags=["两小时内被止损"])] * 19, NOW)
        self.assertEqual((r["proposals"], r["weaknesses"]), ([], []))
        self.assertIn("少于", r["note"])

    def test_proposals_from_evidence(self):
        rows = [rec(-1, 65, ["两小时内被止损"])] * 12 + [rec(1.5, 85)] * 12
        p = {x["param"]: x["suggested"] for x in rv.review(rows, NOW)["proposals"]}
        self.assertEqual(p, {"SIGNAL_MIN_SCORE": 70.0, "ATR_STOP_MULT": 2.5})

    def test_never_suggests_past_limit_or_backwards(self):
        rows = [rec(-1, 65, ["两小时内被止损"])] * 25
        p = rv.review(rows, {**NOW, "ATR_STOP_MULT": 5.0})["proposals"]
        self.assertNotIn("ATR_STOP_MULT", [x["param"] for x in p])

    def test_trade_record_tags(self):
        pos = {"signal_id": "a", "symbol": "X", "side": "SHORT", "entry": 100, "stop": 102, "tp1_done": 0,
               "realized_pnl": -2, "fees_paid": 0.1, "opened_at": "2026-12-08T01:00:00+00:00",
               "closed_at": "2026-12-08T02:00:00+00:00"}
        t = rv.trade_record(pos, {"risk_usdt": 2.1, "initial_stop": 102, "seen_high": 102, "seen_low": 99.8}, {})
        self.assertAlmostEqual(t["r"], -1.0)
        self.assertEqual(t["tags"], ["开仓即走反", "两小时内被止损"])
        self.assertIsNone(rv.trade_record(pos, {}, {}))

    def test_ledger_to_report_records_excursion(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(main, "PAPER_DB_PATH", os.path.join(d, "r.db")):
            main._paper_open_from_webhook({"signal_id": "s1", "symbol": "AAAUSDT", "direction": "LONG"},
                {"entry": 100, "stop": 98, "tp1": 102, "tp2": 104, "quantity": 1, "risk_usdt": 2.1, "initial_stop": 98})
            for px in (101.8, 97.5):
                with mock.patch.object(market_router, "get_tickers", return_value={"AAAUSDT": {"last": str(px)}}):
                    main._paper_engine_cycle()
            rep = main.review_status()
        self.assertTrue(rep["ok"], rep)
        self.assertEqual(rep["overall"]["trades"], 1)
        self.assertEqual(rep["loss_tags"]["浮盈回吐到止损"], 1)

    def test_compare_and_endpoint_guard(self):
        data = {"BTCUSDT": series(2000, 1), "AAAUSDT": series(2000, 2)}
        res = bt.compare(data, 1000.0, "ATR_STOP_MULT", 2.5)
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(res["halves"]), 2)
        self.assertIn(res["result"], ("回测支持", "回测不支持", "样本不足"))
        with mock.patch.dict(os.environ, {"NEXUS_ADMIN_TOKEN": "t"}):
            self.assertEqual(main.review_validate({"param": "ATR_STOP_MULT", "suggested": 2.5}, "x").status_code, 401)
            for bad in ({"param": "LIVE_TRADING", "suggested": 1}, {"param": "ATR_STOP_MULT", "suggested": 99},
                        {"param": [1], "suggested": 2}):
                self.assertEqual(main.review_validate(bad, "t").status_code, 400)


if __name__ == "__main__":
    unittest.main()
