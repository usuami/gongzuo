"""v2.0.0-p19：流动性分档、薄币不当晋级证据、实验室失败重试、开单漏斗（全部离线）。"""
import json, os, sys, time, unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
import funnel, market_router, review_engine, strategy_lab
import test_v200_p1_webhook as p1
from test_v200_p1_webhook import main, _Req


class LiquidityTierTests(unittest.TestCase):
    def setUp(self):
        self.saved = market_router.MODE_PROVIDER
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        for k in ("LIQ_MIN_24H_USDT", "LIQ_MIN_24H_USDT_LIVE", "LIQ_MAX_SPREAD_BPS"):
            os.environ.pop(k, None)

    def tearDown(self):
        market_router.MODE_PROVIDER = self.saved
        self.env.stop()

    def mode(self, m):
        market_router.MODE_PROVIDER = (lambda: m) if m else None

    def test_defaults_per_mode(self):
        self.mode(None);   self.assertEqual(market_router.liquidity_min(), 20_000_000)  # 旧口径不变
        self.mode("live"); self.assertEqual(market_router.liquidity_min(), 20_000_000)
        self.mode("paper"); self.assertEqual(market_router.liquidity_min(), 5_000_000)
        self.mode("demo"); self.assertEqual(market_router.liquidity_min(), 5_000_000)

    def test_relaxing_test_tier_never_relaxes_live(self):
        os.environ["LIQ_MIN_24H_USDT"] = "1000000"  # 例如用户把旧变量改成 100 万
        self.mode("demo"); self.assertEqual(market_router.liquidity_min(), 1_000_000)
        self.mode("live"); self.assertEqual(market_router.liquidity_min(), 20_000_000)
        os.environ["LIQ_MIN_24H_USDT_LIVE"] = "30000000"
        self.assertEqual(market_router.liquidity_min(), 30_000_000)
        self.assertEqual(market_router.liquidity_live_min(), 30_000_000)

    def test_garbage_env_falls_back(self):
        os.environ["LIQ_MIN_24H_USDT"] = "abc"
        self.mode("paper"); self.assertEqual(market_router.liquidity_min(), 5_000_000)

    def test_liquidity_ok_follows_mode_and_keeps_spread_gate(self):
        liq = {"notional_24h_usdt": 8_000_000.0, "spread_bps": 3.0}
        with mock.patch.object(market_router, "liquidity_of", return_value=liq):
            self.mode("paper"); self.assertTrue(market_router.liquidity_ok("AAAUSDT")[0])
            self.mode("live")
            ok, why, _ = market_router.liquidity_ok("AAAUSDT")
            self.assertFalse(ok); self.assertIn("低于门槛", why)
        wide = {"notional_24h_usdt": 8_000_000.0, "spread_bps": 25.0}
        with mock.patch.object(market_router, "liquidity_of", return_value=wide):
            self.mode("paper")
            ok, why, _ = market_router.liquidity_ok("AAAUSDT")
            self.assertFalse(ok); self.assertIn("价差", why)  # 小币价差大，照样被挡

    def test_main_registers_the_mode_provider(self):
        market_router.MODE_PROVIDER = self.saved
        with mock.patch.object(main, "_TRADE_MODE", "demo"):
            self.assertEqual(market_router.MODE_PROVIDER(), "demo")


def tr(net, i, liq=None, notional=100.0, r=None):
    return {"net": net, "r": net if r is None else r, "notional": notional, "liq_24h": liq,
            "closed_at": f"2026-01-01T{i // 60:02d}:{i % 60:02d}:00"}


class ThinCoinEvidenceTests(unittest.TestCase):
    LIVE = 20_000_000.0

    def test_thin_multiplier(self):
        self.assertEqual(strategy_lab.thin_multiplier(None, self.LIVE), 1.0)       # 旧单不惩罚
        self.assertEqual(strategy_lab.thin_multiplier(30e6, self.LIVE), 1.0)
        self.assertEqual(strategy_lab.thin_multiplier(10e6, self.LIVE), 2.0)
        self.assertEqual(strategy_lab.thin_multiplier(5e6, self.LIVE), 4.0)
        self.assertEqual(strategy_lab.thin_multiplier(1e6, self.LIVE), 4.0)        # 封顶 4 倍
        self.assertEqual(strategy_lab.thin_multiplier("x", self.LIVE), 1.0)
        self.assertEqual(strategy_lab.thin_multiplier(5e6, None), 1.0)

    def test_thin_trades_pay_more_slippage(self):
        deep = strategy_lab.adjusted_net(tr(1.0, 0, 50e6), 0.0002, self.LIVE)
        thin = strategy_lab.adjusted_net(tr(1.0, 0, 5e6), 0.0002, self.LIVE)
        self.assertAlmostEqual(1.0 - deep, 2 * 0.0002 * 100)
        self.assertAlmostEqual(1.0 - thin, 4 * 2 * 0.0002 * 100)

    def test_liquid_only_keeps_unknown_and_deep(self):
        rows = [tr(1, 0, None), tr(1, 1, 50e6), tr(1, 2, 5e6), tr(1, 3, 20e6)]
        got = strategy_lab.liquid_only(rows, self.LIVE)
        self.assertEqual([t["closed_at"][-8:-3] for t in got], ["00:00", "00:01", "00:03"])
        self.assertEqual(len(strategy_lab.liquid_only(rows, None)), 4)

    def test_trade_record_carries_liq(self):
        pos = {"entry": 100.0, "stop": 98.0, "quantity": 1.0, "remaining_qty": 0.0, "side": "LONG",
               "realized_pnl": 1.0, "fees_paid": 0.0, "opened_at": "2026-01-01T00:00:00+00:00",
               "closed_at": "2026-01-01T01:00:00+00:00", "last_price": 101.0, "tp1_done": 0, "status": "CLOSED",
               "tp1": 102.0, "tp2": 104.0, "symbol": "AAAUSDT", "signal_id": "x"}
        prev = {"risk_usdt": 2.0, "initial_stop": 98.0, "seen_high": 101.0, "seen_low": 99.5}
        rec = review_engine.trade_record(pos, prev, {"liq_24h": 7_000_000.0, "strategy": "momentum"})
        self.assertEqual(rec["liq_24h"], 7_000_000.0)
        self.assertIsNone(review_engine.trade_record(pos, prev, {})["liq_24h"])


class FixtureBase(unittest.TestCase):
    setUp, tearDown = p1.WebhookGateTests.setUp, p1.WebhookGateTests.tearDown
    _payload, _events = p1.WebhookGateTests._payload, p1.WebhookGateTests._events


class PromotionEvidenceTests(FixtureBase):
    def _insert(self, strategy, net, i, liq):
        sid = f"p18-{strategy}-{i}"
        closed = (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=i)).isoformat()
        with main._paper_connect() as conn:
            conn.execute("INSERT INTO paper_signals VALUES(?,?,?,?,?,?,?)",
                         (sid, "AAAUSDT", "LONG", json.dumps({"strategy": strategy, "liq_24h": liq}), "opened", None, closed))
            conn.execute("""INSERT INTO paper_positions(signal_id,symbol,side,entry,stop,tp1,tp2,quantity,remaining_qty,
                tp1_done,status,realized_pnl,fees_paid,opened_at,closed_at,last_price,preview_json)
                VALUES(?,?,?,?,?,?,?,?,?,0,'CLOSED',?,0,?,?,?,?)""",
                         (sid, "AAAUSDT", "LONG", 100.0, 98.0, 102.0, 104.0, 1.0, 0.0, net, closed, closed, 100.0,
                          json.dumps({"risk_usdt": 1.0, "initial_stop": 98.0, "seen_high": 101.0, "seen_low": 99.0})))
            conn.commit()

    def test_promotion_counts_only_liquid_trades_but_stats_show_all(self):
        main._paper_init()
        for i in range(30):
            self._insert("momentum", 1.0, i, 50e6)         # 深币：30 笔
        for i in range(30, 130):
            self._insert("momentum", 1.0, i, 6e6)           # 薄币：100 笔
        with mock.patch.dict(os.environ, {"LIQ_MIN_24H_USDT_LIVE": "20000000"}):
            row = next(r for r in main._strategies_report()["strategies"] if r["strategy"] == "momentum")
        self.assertEqual(row["stats"]["trades"], 130)
        self.assertEqual(row["stats_liquid"]["trades"], 30)
        self.assertEqual(row["thin_trades"], 100)
        trades_check = next(c for c in row["promotion"]["checks"] if "模拟交易" in c["name"])
        self.assertFalse(trades_check["ok"])                 # 130 笔里只有 30 笔算数
        self.assertEqual(trades_check["detail"], "30 笔")

    def test_webhook_record_stores_liq_and_validation_rejects_are_logged(self):
        os.environ["SIGNAL_MIN_SCORE"] = "0"
        ok = main.webhook_signal(_Req(), self._payload("p18-ok"))
        self.assertTrue(ok.get("accepted"), ok)
        with main._paper_connect() as conn:
            row = conn.execute("SELECT payload_json FROM paper_signals WHERE signal_id=?", ("p18-ok",)).fetchone()
        self.assertIsNotNone(json.loads(row["payload_json"]).get("liq_24h"))
        bad = {**self._payload("p18-bad"), "direction": "short"}   # 1h/4h 向上，做空 → 校验阶段被拒
        res = main.webhook_signal(_Req(), bad)
        self.assertFalse(res["accepted"])
        self.assertIn("SIGNAL_VALIDATION_REJECTED", self._events("p18-bad"))


class FunnelTests(unittest.TestCase):
    def test_bucket(self):
        b = funnel.bucket
        self.assertEqual(b("不满足流动性条件：24h 成交额 3,000,000 USDT 低于门槛 5,000,000"), "流动性/价差")
        self.assertEqual(b("买卖价差 12 bps 高于门槛 8"), "流动性/价差")
        self.assertEqual(b("v2 评分 55 低于门槛 60"), "v2 评分不够")
        self.assertEqual(b("v2 评分方向 SHORT 与信号方向 LONG 不一致"), "v2 评分方向与信号不一致")
        self.assertEqual(b("v2 硬性拦截：RSI 过热"), "v2 硬性拦截")
        self.assertEqual(b("BTC 不配合（1h 涨、4h 跌，趋势不对齐），做多不开单"), "BTC 不配合")
        self.assertEqual(b("AAAUSDT 趋势未同向做空"), "1h/4h 趋势不同向")
        self.assertEqual(b("盈亏比 1.80 < 1:2"), "盈亏比不足")
        self.assertEqual(b("所需保证金超过可用"), "仓位/保证金/名义价值限制")
        self.assertEqual(b(None), "其他")

    def test_build_sorts_and_hints(self):
        ev = [{"event": "SIGNAL_GATE_REJECTED", "detail": {"reason": "不满足流动性条件：24h 成交额 1 低于门槛 5"}}] * 8 \
            + [{"event": "SIGNAL_VALIDATION_REJECTED", "detail": {"reason": "BTC 不配合"}}] * 2 \
            + [{"event": "LAB_SCAN", "detail": {"symbols": 100, "signals": 0, "opened": 0, "rejected_reasons": {}}}] * 3
        out = funnel.build(6, ev, {"opened": 2, "rejected": 5}, {"current_min": 5e6, "live_min": 2e7})
        self.assertEqual(out["webhook"]["rejected"], 10)
        self.assertEqual(out["webhook"]["opened"], 2)
        self.assertEqual(out["webhook"]["by_reason"][0], {"bucket": "流动性/价差", "count": 8, "example": out["webhook"]["by_reason"][0]["example"]})
        self.assertEqual(out["lab"]["scans"], 3)
        self.assertEqual(out["lab"]["symbols_per_scan"], 100)
        text = " ".join(out["hints"])
        self.assertIn("流动性/价差", text); self.assertIn("0 个策略信号", text)
        self.assertIn("不计入实盘晋级证据", text)

    def test_empty_window_hint(self):
        out = funnel.build(6, [], {}, {"current_min": 5e6, "live_min": 2e7})
        self.assertTrue(any("没有收到任何" in h for h in out["hints"]))


class FunnelEndpointAndLabTests(FixtureBase):
    def test_endpoint_reads_events_and_signals(self):
        main._paper_init()
        main._log_validation_reject("f1", "AAAUSDT", "LONG", "BTC 不配合（1h 涨、4h 跌，趋势不对齐），做多不开单")
        main._log_validation_reject("f2", "AAAUSDT", "LONG", "BTC 不配合")
        main._log_lab_scan({"bar": 1, "symbols": 80, "signals": 3, "opened": [{"strategy": "momentum"}],
                            "rejected": [{"reason": "保证金不足"}], "skipped": None})
        out = main.funnel_status(6)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["webhook"]["by_reason"][0]["bucket"], "BTC 不配合")
        self.assertEqual(out["lab"]["scans"], 1)
        self.assertEqual(out["lab"]["opened"], 1)
        self.assertEqual(out["lab"]["rejected_by_reason"][0]["bucket"], "仓位/保证金/名义价值限制")
        self.assertEqual(out["liquidity"]["live_min"], market_router.liquidity_live_min())
        self.assertTrue(main.funnel_status(hours="x")["ok"] is False)  # 非法参数不抛 500

    def test_hours_window_excludes_old_events(self):
        main._paper_init()
        with main._paper_connect() as conn:
            conn.execute("INSERT INTO paper_events(signal_id,event,detail_json,created_at) VALUES(?,?,?,?)",
                         ("old", "SIGNAL_GATE_REJECTED", json.dumps({"reason": "评分低于门槛"}),
                          (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()))
            conn.commit()
        self.assertEqual(main.funnel_status(6)["webhook"]["rejected"], 0)
        self.assertEqual(main.funnel_status(48)["webhook"]["rejected"], 1)

    def test_lab_scan_event_is_written_with_reason_counts(self):
        main._paper_init()
        main._log_lab_scan({"bar": 7, "symbols": 5, "signals": 2, "opened": [],
                            "rejected": [{"reason": "A"}, {"reason": "A"}, {"reason": "B"}], "skipped": None})
        with main._paper_connect() as conn:
            d = json.loads(conn.execute("SELECT detail_json FROM paper_events WHERE event='LAB_SCAN'").fetchone()["detail_json"])
        self.assertEqual(d["rejected_reasons"], {"A": 2, "B": 1})
        self.assertEqual((d["symbols"], d["signals"], d["opened"]), (5, 2, 0))


class LabRetryTests(unittest.TestCase):
    BAR0 = 3600 * 500_000  # 整点

    def setUp(self):
        self.saved = dict(main._LAB)
        main._LAB.update(last_bar=None, needs_retry=False, retries=0, last_try=0.0)

    def tearDown(self):
        main._LAB.clear(); main._LAB.update(self.saved)

    def test_first_scan_waits_until_90s_after_the_hour(self):
        self.assertFalse(main._lab_should_scan(self.BAR0 + 60))
        self.assertTrue(main._lab_should_scan(self.BAR0 + 90))

    def test_no_retry_when_scan_was_fine(self):
        main._LAB.update(last_bar=500_000, needs_retry=False)
        self.assertFalse(main._lab_should_scan(self.BAR0 + 400))

    def test_retries_transient_failures_within_window_and_cap(self):
        main._LAB.update(last_bar=500_000, needs_retry=True, retries=0, last_try=self.BAR0 + 90)
        self.assertFalse(main._lab_should_scan(self.BAR0 + 150))          # 间隔不够 2 分钟
        self.assertTrue(main._lab_should_scan(self.BAR0 + 211))
        main._LAB["retries"] = 5
        self.assertFalse(main._lab_should_scan(self.BAR0 + 600))          # 次数用完
        main._LAB.update(retries=1, last_try=self.BAR0 + 100)
        self.assertFalse(main._lab_should_scan(self.BAR0 + 901 + 100))    # 超过 15 分钟窗口，信号不新鲜了
        self.assertTrue(main._lab_should_scan(self.BAR0 + 3600 + 90))     # 下一根 K 线照常扫

    def test_scan_marks_transient_only_for_recoverable_blocks(self):
        with mock.patch.object(main, "_entries_blocked", return_value="OKX 行情异常，停止新开仓：X"), \
                mock.patch.object(main, "_ENTRIES_HALTED", False):
            self.assertTrue(main._lab_scan_once(1)["transient"])
        with mock.patch.object(main, "_entries_blocked", return_value="已手动停止新开仓"), \
                mock.patch.object(main, "_ENTRIES_HALTED", True):
            self.assertFalse(main._lab_scan_once(1)["transient"])           # 手动停开仓：重试没意义


class LabRecordTests(FixtureBase):
    def test_lab_position_stores_liquidity(self):
        sig = {"strategy": "momentum", "symbol": "AAAUSDT", "side": "LONG", "reason": "r", "atr": 1.0,
               "bar": 1, "liq": 9_000_000.0}
        with mock.patch.object(main, "_AI_CAPITAL_USDT", 1000.0):
            res = main._lab_open(sig, self.up1[-1]["close"])
        self.assertTrue(res["opened"], res)
        with main._paper_connect() as conn:
            row = conn.execute("SELECT payload_json FROM paper_signals WHERE signal_id=?", (res["signal_id"],)).fetchone()
        self.assertEqual(json.loads(row["payload_json"])["liq_24h"], 9_000_000.0)


class VersionTests(unittest.TestCase):
    def test_version(self):
        self.assertEqual(main.VERSION, "2.0.0-p19")
        self.assertEqual(main.app.version, "2.0.0-p19")
        self.assertEqual(main._strategy_scan_limit() if "STRATEGY_SCAN_SYMBOLS" not in os.environ else 120, 120)


if __name__ == "__main__":
    unittest.main()
