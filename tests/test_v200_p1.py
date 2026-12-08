"""v2.0 阶段 1 测试：评分引擎、流动性币池、扫描器、webhook v2 门槛。全部离线。"""
import os, random, sys, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import market_router, signal_engine, signal_scanner


def candles(n, start=100.0, drift=0.001, noise=0.006, vol=100.0, last_vol=None, seed=1, step_ms=3600_000):
    rnd = random.Random(seed)
    rows, px = [], start
    for i in range(n):
        o = px
        px = px * (1 + drift + rnd.uniform(-noise, noise))
        hi, lo = max(o, px) * 1.002, min(o, px) * 0.998
        rows.append({"time": i * step_ms, "open": o, "high": hi, "low": lo, "close": px,
                     "volume": vol, "closed": True})
    if last_vol is not None:
        rows[-1]["volume"] = last_vol
    return rows


BTC_LONG = {"ok": True, "direction": "LONG", "cooperates": True}
BTC_SHORT = {"ok": True, "direction": "SHORT", "cooperates": False}


class IndicatorTests(unittest.TestCase):
    def test_ema_constant(self):
        e = signal_engine.ema_series([5.0] * 30, 10)
        self.assertIsNone(e[8]); self.assertAlmostEqual(e[-1], 5.0)

    def test_rsi_extremes(self):
        self.assertEqual(signal_engine.rsi([float(i) for i in range(1, 40)]), 100.0)
        self.assertAlmostEqual(signal_engine.rsi([float(40 - i) for i in range(40)]), 0.0)
        alt = [100 + (i % 2) for i in range(60)]
        self.assertTrue(40 < signal_engine.rsi(alt) < 60)
        self.assertIsNone(signal_engine.rsi([1.0, 2.0]))

    def test_atr_constant_range(self):
        rows = [{"high": 11.0, "low": 9.0, "close": 10.0} for _ in range(30)]
        self.assertAlmostEqual(signal_engine.atr(rows, 14), 2.0)

    def test_volume_ratio(self):
        rows = [{"volume": 100.0}] * 20 + [{"volume": 250.0}]
        self.assertAlmostEqual(signal_engine.volume_ratio(rows, 20), 2.5)
        self.assertIsNone(signal_engine.volume_ratio(rows[:5], 20))

    def test_macd_hist_sign(self):
        # MACD 柱是动量的变化：先走平再启动，柱的符号才与新方向一致
        flat = [100.0] * 50
        up = flat + [100 * 1.01 ** i for i in range(1, 16)]
        down = flat + [100 * 0.99 ** i for i in range(1, 16)]
        self.assertGreater(signal_engine.macd_hist(up)[0], 0)
        self.assertLess(signal_engine.macd_hist(down)[0], 0)
        self.assertIsNone(signal_engine.macd_hist(up[:20]))

    def test_oi_change(self):
        hist = [{"oi_ccy": 100.0}] * 8 + [{"oi_ccy": 103.0}]
        self.assertAlmostEqual(signal_engine.oi_change_pct(hist, 4), 3.0)
        self.assertIsNone(signal_engine.oi_change_pct(hist[:3], 4))

    def test_market_context_matches_v195_rule(self):
        h1, h4 = candles(100, drift=0.002), candles(100, drift=0.002, step_ms=4 * 3600_000)
        ctx = signal_engine.market_context(h1, h4)
        self.assertEqual(ctx["direction"], "LONG"); self.assertTrue(ctx["cooperates"])


class ScoreTests(unittest.TestCase):
    def setUp(self):
        self.up1 = candles(100, drift=0.0015, noise=0.008, last_vol=250.0, seed=3)
        self.up4 = candles(100, drift=0.004, noise=0.01, seed=4, step_ms=4 * 3600_000)
        self.dn1 = candles(100, drift=-0.0015, noise=0.008, last_vol=250.0, seed=5)
        self.dn4 = candles(100, drift=-0.004, noise=0.01, seed=6, step_ms=4 * 3600_000)

    def test_uptrend_is_long_with_bounded_score(self):
        r = signal_engine.score_symbol("XUSDT", self.up1, self.up4, BTC_LONG, 0.00005, 3.0, threshold=60)
        self.assertTrue(r["ok"]); self.assertEqual(r["direction"], "LONG")
        self.assertTrue(0 <= r["score"] <= 100)
        self.assertEqual(set(r["components"]), set(signal_engine.WEIGHTS))
        self.assertEqual(sum(c["max"] for c in r["components"].values()), 100)
        self.assertTrue(r["data_complete"])

    def test_downtrend_is_short_and_not_blocked_by_btc_long_rule(self):
        r = signal_engine.score_symbol("XUSDT", self.dn1, self.dn4, BTC_SHORT, -0.00005, 3.0, threshold=0)
        self.assertEqual(r["direction"], "SHORT")
        self.assertFalse(any("BTC" in g for g in r["gates"]), r["gates"])

    def test_long_blocked_when_btc_not_cooperating(self):
        btc = {"ok": True, "direction": None, "cooperates": False}
        r = signal_engine.score_symbol("XUSDT", self.up1, self.up4, btc, 0.0, 1.0, threshold=0)
        self.assertTrue(any("BTC" in g for g in r["gates"])); self.assertFalse(r["eligible"])

    def test_long_blocked_when_btc_unknown(self):
        r = signal_engine.score_symbol("XUSDT", self.up1, self.up4, None, 0.0, 1.0, threshold=0)
        self.assertFalse(r["eligible"])

    def test_extreme_funding_blocks_crowded_side_only(self):
        r = signal_engine.score_symbol("XUSDT", self.up1, self.up4, BTC_LONG, 0.002, 3.0, threshold=0)
        self.assertTrue(any("资金费率" in g for g in r["gates"])); self.assertFalse(r["eligible"])
        s = signal_engine.score_symbol("XUSDT", self.dn1, self.dn4, BTC_SHORT, 0.002, 3.0, threshold=0)
        self.assertFalse(any("资金费率" in g for g in s["gates"]))

    def test_missing_derivatives_normalised_not_faked(self):
        r = signal_engine.score_symbol("XUSDT", self.up1, self.up4, BTC_LONG, None, None, threshold=0)
        self.assertFalse(r["data_complete"])
        self.assertFalse(r["components"]["oi"]["available"]); self.assertFalse(r["components"]["funding"]["available"])
        self.assertEqual(r["max_points"], 75)
        self.assertAlmostEqual(r["score"], round(r["raw_points"] / 75 * 100, 1))

    def test_unaligned_has_no_direction(self):
        r = signal_engine.score_symbol("XUSDT", self.up1, self.dn4, BTC_LONG)
        self.assertTrue(r["ok"]); self.assertIsNone(r["direction"]); self.assertFalse(r["eligible"])

    def test_not_enough_candles(self):
        r = signal_engine.score_symbol("XUSDT", self.up1[:30], self.up4, BTC_LONG)
        self.assertFalse(r["ok"]); self.assertFalse(r["eligible"])

    def test_low_volatility_gate(self):
        flat1 = [{**c, "high": c["close"] * 1.00001, "low": c["close"] * 0.99999} for c in
                 candles(100, drift=0.0003, noise=0.00005, seed=8)]
        flat4 = candles(100, drift=0.001, noise=0.0001, seed=9, step_ms=4 * 3600_000)
        r = signal_engine.score_symbol("XUSDT", flat1, flat4, BTC_LONG, 0.0, 1.0, threshold=0)
        self.assertTrue(any("波动过低" in g for g in r["gates"]), r["gates"])

    def test_eligible_requires_threshold_and_no_gates(self):
        r = signal_engine.score_symbol("XUSDT", self.up1, self.up4, BTC_LONG, 0.00005, 3.0, threshold=101)
        self.assertFalse(r["eligible"])


class LiquidityAndScannerTests(unittest.TestCase):
    TICKERS = {
        "AAAUSDT": {"last": "10", "bidPx": "9.999", "askPx": "10.001", "volCcy24h": "5000000"},   # 5000 万, 2bps
        "BBBUSDT": {"last": "1", "bidPx": "0.99", "askPx": "1.01", "volCcy24h": "50000000"},       # 价差 200bps
        "CCCUSDT": {"last": "1", "bidPx": "0.9999", "askPx": "1.0001", "volCcy24h": "1000000"},    # 100 万
    }

    def setUp(self):
        market_router._CACHE.clear()
        self.p = [mock.patch.object(market_router, "get_tickers", return_value=self.TICKERS),
                  mock.patch.object(market_router, "get_okx_universe", return_value={k: {} for k in self.TICKERS})]
        for x in self.p: x.start()
        os.environ.pop("LIQ_MIN_24H_USDT", None); os.environ.pop("LIQ_MAX_SPREAD_BPS", None)

    def tearDown(self):
        for x in self.p: x.stop()

    def test_liquidity_rules(self):
        self.assertTrue(market_router.liquidity_ok("AAAUSDT")[0])
        ok, why, _ = market_router.liquidity_ok("BBBUSDT"); self.assertFalse(ok); self.assertIn("价差", why)
        ok, why, _ = market_router.liquidity_ok("CCCUSDT"); self.assertFalse(ok); self.assertIn("成交额", why)
        self.assertFalse(market_router.liquidity_ok("ZZZUSDT")[0])

    def test_universe_filters_and_sorts(self):
        self.assertEqual([x["symbol"] for x in market_router.get_liquid_universe()], ["AAAUSDT"])
        os.environ["LIQ_MIN_24H_USDT"] = "100000"; os.environ["LIQ_MAX_SPREAD_BPS"] = "500"
        try:
            self.assertEqual([x["symbol"] for x in market_router.get_liquid_universe()],
                             ["AAAUSDT", "BBBUSDT", "CCCUSDT"][:1] + ["BBBUSDT", "CCCUSDT"])
        finally:
            os.environ.pop("LIQ_MIN_24H_USDT"); os.environ.pop("LIQ_MAX_SPREAD_BPS")

    def _patch_market(self):
        up1 = candles(100, drift=0.0015, noise=0.008, last_vol=250.0, seed=3)
        up4 = candles(100, drift=0.004, noise=0.01, seed=4, step_ms=4 * 3600_000)
        return [mock.patch.object(market_router, "cached_candles",
                                  side_effect=lambda s, i, l=100, ttl=45: up1 if i == "1h" else up4),
                mock.patch.object(market_router, "get_funding_rate", return_value=0.00005),
                mock.patch.object(market_router, "get_oi_history",
                                  return_value=[{"oi_ccy": 100.0}] * 8 + [{"oi_ccy": 103.0}])]

    def test_scan_two_stage_and_cache(self):
        signal_scanner._SCAN.update(at=0.0, data=None)
        ps = self._patch_market()
        for x in ps: x.start()
        try:
            res = signal_scanner.scan(force=True)
            self.assertTrue(res["ok"]); self.assertEqual(res["universe_size"], 1)
            self.assertEqual(res["scanned"], 1)
            self.assertFalse(res["cached"])
            self.assertTrue(signal_scanner.scan()["cached"])
            top = res["ranked"][0]
            self.assertEqual(top["symbol"], "AAAUSDT"); self.assertEqual(top["direction"], "LONG")
        finally:
            for x in ps: x.stop()

    def test_webhook_gate_paths(self):
        ps = self._patch_market()
        for x in ps: x.start()
        try:
            self.assertFalse(signal_scanner.webhook_gate("BBBUSDT", "LONG")["ok"])          # 流动性
            wrong = signal_scanner.webhook_gate("AAAUSDT", "SHORT")                          # 方向不一致
            self.assertFalse(wrong["ok"]); self.assertIn("不一致", wrong["reason"])
            os.environ["SIGNAL_MIN_SCORE"] = "101"
            try:
                low = signal_scanner.webhook_gate("AAAUSDT", "LONG")
                self.assertFalse(low["ok"])
            finally:
                os.environ.pop("SIGNAL_MIN_SCORE")
        finally:
            for x in ps: x.stop()

    def test_webhook_gate_rejects_when_market_data_fails(self):
        with mock.patch.object(market_router, "cached_candles", side_effect=RuntimeError("down")):
            r = signal_scanner.webhook_gate("AAAUSDT", "LONG")
        self.assertFalse(r["ok"])


if __name__ == "__main__":
    unittest.main()
