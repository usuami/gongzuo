"""v2.0 阶段 1：webhook 的 v2 门槛集成测试（离线，SQLite 临时库）。需要 fastapi 才能导入 main。"""
import json, os, sys, tempfile, unittest
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("PAPER_DB_PATH", os.path.join(tempfile.mkdtemp(), "t.sqlite3"))
os.environ["SIGNAL_WEBHOOK_SECRET"] = "unit-test-secret"
import market_router, signal_scanner
from test_v200_p1 import candles

try:
    import main
except ImportError as exc:  # pragma: no cover
    main = None


class _Req:
    headers = {"x-webhook-secret": "unit-test-secret"}


@unittest.skipIf(main is None, "fastapi 未安装")
class WebhookGateTests(unittest.TestCase):
    def setUp(self):
        main._paper_init()
        with main._paper_connect() as conn:  # 每个用例从空账本开始，避免“同币已有仓”串扰
            for t in ("paper_events", "paper_positions", "paper_signals"):
                conn.execute(f"DELETE FROM {t}")
            conn.commit()
        main._WEBHOOK_SEEN_IDS.clear()
        signal_scanner._SCAN.update(at=0.0, data=None)
        market_router._CACHE.clear()
        self.up1 = candles(100, drift=0.0015, noise=0.008, last_vol=250.0, seed=3)
        self.up4 = candles(100, drift=0.004, noise=0.01, seed=4, step_ms=4 * 3600_000)
        rules = {"instId": "AAA-USDT-SWAP", "ctVal": 1.0, "ctValCcy": "AAA", "baseCcy": "AAA",
                 "lotSz": 0.01, "minSz": 0.01, "tickSz": 0.0001, "ctMult": 1.0}
        tickers = {"AAAUSDT": {"last": "10", "bidPx": "9.999", "askPx": "10.001", "volCcy24h": "5000000"},
                   "BTCUSDT": {"last": "50000", "bidPx": "49999", "askPx": "50001", "volCcy24h": "100000"}}
        self.patches = [
            mock.patch.object(market_router, "get_instrument", return_value={"instId": "AAA-USDT-SWAP"}),
            mock.patch.object(market_router, "instrument_size_rules", return_value=rules),
            mock.patch.object(market_router, "get_tickers", return_value=tickers),
            mock.patch.object(market_router, "get_okx_universe", return_value={k: {} for k in tickers}),
            mock.patch.object(market_router, "routed_candles",
                              side_effect=lambda s, i, l=100: self.up1 if i == "1h" else self.up4),
            mock.patch.object(market_router, "get_funding_rate", return_value=0.00005),
            mock.patch.object(market_router, "get_oi_history",
                              return_value=[{"oi_ccy": 100.0}] * 8 + [{"oi_ccy": 103.0}]),
            # v2.0.0-p14：这些夹具早于保证金门，平账 + v2 目标杠杆定仓
            # （名义 = 目标杠杆 × 权益）算出的保证金 ≈ 权益本身，1.05 缓冲
            # 会拦住每一个首单。这里把缓冲 patch 成 1.0，让 webhook/阶梯/
            # 跟踪这些与保证金无关的逻辑照常可测；保证金门本身由 p14
            # 的专用测试覆盖（tests/test_v200_p14.py）。
            mock.patch.object(main, "MARGIN_BUFFER", 1.0),
        ]
        for p in self.patches: p.start()
        for k in ("LIVE_TRADING", "DRY_RUN"): os.environ.pop(k, None)
        main._LIVE_ENABLED = False

    def tearDown(self):
        for p in self.patches: p.stop()
        os.environ.pop("SIGNAL_V2_GATE", None); os.environ.pop("SIGNAL_MIN_SCORE", None)

    def _payload(self, sid):
        return {"symbol": "AAAUSDT", "direction": "long", "price": self.up1[-1]["close"],
                "source": "trend-workbench", "id": sid, "ts": datetime.now(timezone.utc).isoformat()}

    def _events(self, sid):
        with main._paper_connect() as conn:
            return [r["event"] for r in conn.execute("SELECT event FROM paper_events WHERE signal_id=?", (sid,)).fetchall()]

    def test_gate_rejects_low_score_and_logs_event(self):
        os.environ["SIGNAL_MIN_SCORE"] = "101"
        res = main.webhook_signal(_Req(), self._payload("sig-gate-1"))
        self.assertFalse(res["accepted"]); self.assertEqual(res.get("gate"), "v2")
        self.assertIn("评分", res["reason"])
        self.assertIn("SIGNAL_GATE_REJECTED", self._events("sig-gate-1"))

    def test_gate_pass_opens_paper_position_with_score_recorded(self):
        os.environ["SIGNAL_MIN_SCORE"] = "0"
        res = main.webhook_signal(_Req(), self._payload("sig-pass-1"))
        self.assertTrue(res.get("accepted"), res)
        self.assertEqual(res["mode"], "paper"); self.assertTrue(res["paper_trade_opened"])
        self.assertIsNotNone(res.get("signal_score"))
        with main._paper_connect() as conn:
            row = conn.execute("SELECT payload_json FROM paper_signals WHERE signal_id=?", ("sig-pass-1",)).fetchone()
        self.assertIn("signal_score", json.loads(row["payload_json"]))

    def test_gate_can_be_disabled_for_rollback(self):
        os.environ["SIGNAL_V2_GATE"] = "false"; os.environ["SIGNAL_MIN_SCORE"] = "101"
        res = main.webhook_signal(_Req(), self._payload("sig-off-1"))
        self.assertNotEqual(res.get("gate"), "v2")

    def test_health_reports_engine(self):
        h = main.health()
        self.assertEqual(h["signal_engine"]["name"], "v2.0-phase1")


if __name__ == "__main__":
    unittest.main()
