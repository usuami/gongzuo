"""候选筛选器（screener-v1）：事件构造、聚类 t 值、判定规则、功效（植入优势能被发现）、零假设（随机游走不会通过）。全部离线。"""
import json, math, os, random, sys, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
import market_router, screener as sc
import test_v200_p1_webhook as p1
from test_v200_p1_webhook import main

DAY, HOUR = sc.DAY_MS, sc.HOUR_MS
T0 = 1_700_000_000_000 // DAY * DAY  # 对齐到整天


def bars_from_closes(closes, bar_ms, t0=T0):
    out = []
    for i, c in enumerate(closes):
        o = closes[i - 1] if i else c
        out.append({"time": t0 + i * bar_ms, "open": o, "high": max(o, c), "low": min(o, c), "close": c, "volume": 1.0})
    return out


def walk(n, bar_ms, seed, drift=0.0, vol=0.01, t0=T0):
    r, p, c = random.Random(seed), 100.0, []
    for _ in range(n):
        p *= math.exp(drift + vol * r.gauss(0, 1))
        c.append(p)
    return bars_from_closes(c, bar_ms, t0)


class FreezeTests(unittest.TestCase):
    def test_definition_is_frozen(self):
        self.assertTrue(sc.frozen_ok(), "候选或规则被改动：改了就要有意识地升 VERSION 并更新 FROZEN_HASH")

    def test_changing_a_candidate_breaks_the_freeze(self):
        with mock.patch.dict(sc.CANDIDATES["C2_h1_extreme_reversal"], {"z": 2.0}):
            self.assertNotEqual(sc._definition_hash(), sc.FROZEN_HASH)
        with mock.patch.dict(sc.CRITERIA, {"t_min": 2.0}):
            self.assertNotEqual(sc._definition_hash(), sc.FROZEN_HASH)

    def test_run_refuses_when_not_frozen(self):
        with mock.patch.object(sc, "FROZEN_HASH", "x"):
            self.assertFalse(sc.run(["A"], 300, loader=lambda *a: [])["ok"])

    def test_cost_is_014_percent_by_default(self):
        self.assertAlmostEqual(sc.round_trip_cost(), 0.0014)


class BreakoutTests(unittest.TestCase):
    SPEC = sc.CANDIDATES["C1A_daily_breakout"]

    def closes(self):
        return [100.0] * 25 + [110.0, 110.0, 112.0, 120.0, 121.0]

    def test_exact_entry_exit_and_returns(self):
        ev = sc.breakout_events("AAA", bars_from_closes(self.closes(), DAY), self.SPEC)
        self.assertEqual(len(ev), 1)
        e = ev[0]
        self.assertEqual((e["side"], e["t"]), (1, T0 + 26 * DAY))      # 信号在第 25 根收盘，下一根开盘入场
        self.assertAlmostEqual(e["r"]["primary"], 112 / 110 - 1)        # 持有 2 天后的开盘出场
        self.assertAlmostEqual(e["r"]["24h"], 0.0)
        self.assertAlmostEqual(e["r"]["72h"], 120 / 110 - 1)

    def test_short_side(self):
        c = [100.0] * 25 + [90.0, 90.0, 88.0, 80.0, 79.0]
        e = sc.breakout_events("AAA", bars_from_closes(c, DAY), self.SPEC)[0]
        self.assertEqual(e["side"], -1)
        self.assertAlmostEqual(e["r"]["primary"], -(88 / 90 - 1))

    def test_signal_does_not_depend_on_the_future(self):
        a = sc.breakout_events("A", bars_from_closes(self.closes(), DAY), self.SPEC)
        c2 = self.closes()[:27] + [50.0, 200.0, 10.0]
        b = sc.breakout_events("A", bars_from_closes(c2, DAY), self.SPEC)
        self.assertEqual((a[0]["t"], a[0]["side"]), (b[0]["t"], b[0]["side"]))  # 决策只用已收盘数据

    def test_no_overlapping_entries_and_gaps_are_skipped(self):
        c = [100.0] * 25 + [110, 112, 114, 116, 118, 120, 122, 124]
        ev = sc.breakout_events("A", bars_from_closes(c, DAY), self.SPEC)
        times = [e["t"] for e in ev]
        self.assertTrue(all(b - a >= 2 * DAY for a, b in zip(times, times[1:])))  # 持有 2 天内不重复入场
        gap = bars_from_closes(self.closes(), DAY)
        del gap[26]                                                               # 缺一根 → 入场那根不连续
        self.assertEqual(sc.breakout_events("A", gap, self.SPEC), [])

    def test_h4_spec_uses_4h_holds_in_hours(self):
        spec = sc.CANDIDATES["C1B_h4_breakout"]
        c = [100.0] * 50 + [110.0] * 2 + [111.0] * 30
        ev = sc.breakout_events("A", bars_from_closes(c, 4 * HOUR), spec)
        self.assertTrue(ev)
        self.assertTrue({"primary", "48h", "24h", "72h"} <= set(ev[0]["r"]))


class ReversalTests(unittest.TestCase):
    SPEC = sc.CANDIDATES["C2_h1_extreme_reversal"]

    def series(self, spike):
        c, p = [], 100.0
        for i in range(120):
            p *= 1 + (0.001 if i % 2 else -0.001)
            c.append(p)
        c.append(c[-1] * (1 + spike))
        c += [c[-1]] * 8
        return bars_from_closes(c, HOUR)

    def test_fades_an_up_spike(self):
        bars = self.series(0.02)
        ev = sc.reversal_events("A", bars, self.SPEC)
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["side"], -1)
        self.assertEqual(ev[0]["t"], bars[121]["time"])                       # 第 120 根是尖峰，下一根开盘入场
        self.assertAlmostEqual(ev[0]["r"]["primary"], -(bars[125]["open"] / bars[121]["open"] - 1))  # 持有 4 小时

    def test_fades_a_down_spike_and_ignores_small_moves(self):
        self.assertEqual(sc.reversal_events("A", self.series(-0.02), self.SPEC)[0]["side"], 1)
        self.assertEqual(sc.reversal_events("A", self.series(0.0015), self.SPEC), [])

    def test_flat_series_has_no_signals(self):
        self.assertEqual(sc.reversal_events("A", bars_from_closes([100.0] * 200, HOUR), self.SPEC), [])


class XsecTests(unittest.TestCase):
    SPEC = sc.CANDIDATES["C3_xsec_momentum_7d"]

    def universe(self, n=12, days=40):
        out = {}
        for k in range(n):
            out[f"C{k:02d}"] = bars_from_closes([100 * (1 + (k - n / 2) * 0.002) ** i for i in range(days)], DAY)
        return out

    def test_long_winners_short_losers_with_next_open_entry(self):
        ev = sc.xsec_events(self.universe(), self.SPEC)
        first = [e for e in ev if e["t"] == ev[0]["t"]]
        self.assertEqual(len(first), 4)                                  # 12 个币 × 20% = 2 多 + 2 空
        self.assertEqual({e["sym"] for e in first if e["side"] == 1}, {"C11", "C10"})
        self.assertEqual({e["sym"] for e in first if e["side"] == -1}, {"C00", "C01"})
        self.assertTrue(all(e["r"]["primary"] > 0 for e in first))     # 动量在这批数据里延续
        self.assertEqual(ev[0]["t"], T0 + 8 * DAY)                       # 第 7 天收盘排名，第 8 天开盘入场
        self.assertTrue(all(b["t"] - a["t"] in (0, 7 * DAY) for a, b in zip(ev, ev[1:])))

    def test_needs_min_universe(self):
        self.assertEqual(sc.xsec_events(self.universe(9), self.SPEC), [])

    def test_variant_with_daily_rebalance(self):
        ev = sc.xsec_events(self.universe(), self.SPEC, hold=1, step=1)
        self.assertGreater(len(ev), len(sc.xsec_events(self.universe(), self.SPEC)))
        self.assertIn("24h", ev[0]["r"])


def mkev(t, r, side=1, sym="A"):
    return {"t": t, "sym": sym, "side": side, "r": {"primary": r}}


class SummaryTests(unittest.TestCase):
    COST = 0.0014

    def test_cluster_t_matches_hand_formula_and_is_lower_than_naive(self):
        # 10 天，每天 5 笔完全相同（几个币同涨同跌）：有效独立样本只有 10 个
        vals = [0.012, 0.004, 0.02, -0.003, 0.01, 0.008, 0.015, 0.0, 0.006, 0.011]
        ev = [mkev(T0 + d * DAY, v, sym=f"S{j}") for d, v in enumerate(vals) for j in range(5)]
        s = sc.summarize(ev, "primary", self.COST, 1, (T0, T0 + 10 * DAY))
        net = [v - self.COST for v in vals]
        xbar = sum(net) / 10
        var = 10 / 9 * sum((5 * (x - xbar)) ** 2 for x in net) / 50 ** 2
        self.assertAlmostEqual(s["t_net"], round(xbar / math.sqrt(var), 2), places=2)
        self.assertEqual((s["n"], s["blocks"]), (50, 10))
        self.assertLess(s["t_net"], s["t_net_naive"] * 0.6)   # 不聚类的 t 被明显高估

    def test_block_length_groups_adjacent_days(self):
        base = T0 // (3 * DAY) * (3 * DAY)  # 对齐到 3 天块边界（块按绝对时间划分）
        ev = [mkev(base + d * DAY, 0.01) for d in range(9)]
        self.assertEqual(sc.summarize(ev, "primary", self.COST, 3, (base, base + 9 * DAY))["blocks"], 3)

    def test_halves_and_sides(self):
        ev = [mkev(T0 + d * DAY, 0.02, side=1) for d in range(5)] + [mkev(T0 + (5 + d) * DAY, -0.02, side=-1) for d in range(5)]
        s = sc.summarize(ev, "primary", self.COST, 1, (T0, T0 + 10 * DAY))
        self.assertGreater(s["halves"][0]["mean_net_pct"], 0)
        self.assertLess(s["halves"][1]["mean_net_pct"], 0)
        self.assertEqual((s["by_side"]["long"]["n"], s["by_side"]["short"]["n"]), (5, 5))

    def edge_events(self, mean, days=90, per_day=3, seed=1, second_half_shift=0.0, noise=0.004, common_sd=0.004):
        rnd = random.Random(seed)
        out = []
        for d in range(days):
            common = rnd.gauss(0, common_sd)
            for j in range(per_day):
                m = mean + (second_half_shift if d >= days // 2 else 0.0)
                out.append(mkev(T0 + d * DAY + j * HOUR, m + common + rnd.gauss(0, noise), sym=f"S{j}"))
        return out

    def judged(self, ev, days=90):
        s = sc.summarize(ev, "primary", self.COST, 1, (T0, T0 + days * DAY))
        return s, sc.judge(s, self.COST)

    def test_strong_consistent_edge_passes(self):
        s, j = self.judged(self.edge_events(0.01))
        self.assertEqual(j["status"], "通过", j)
        self.assertTrue(all(c["ok"] for c in j["checks"]))

    def test_gross_below_twice_cost_fails_even_if_positive_and_significant(self):
        s, j = self.judged(self.edge_events(0.002, noise=0.001, common_sd=0.0005))  # 毛 0.2% > 成本 0.14% 但 < 0.28%
        self.assertEqual(j["status"], "未通过")
        self.assertFalse(j["checks"][0]["ok"])                     # 只有“2 倍成本”这一条不过
        self.assertTrue(all(c["ok"] for c in j["checks"][1:]), j["checks"])
        self.assertGreater(s["mean_net_pct"], 0)
        self.assertGreater(s["t_net"], 3)

    def test_negative_second_half_fails(self):
        s, j = self.judged(self.edge_events(0.01, second_half_shift=-0.02))
        self.assertEqual(j["status"], "未通过")
        self.assertFalse(j["checks"][1]["ok"])

    def test_low_t_fails(self):
        rnd = random.Random(3)
        ev = [mkev(T0 + d * DAY, 0.006 + rnd.gauss(0, 0.05)) for d in range(120)]
        s, j = self.judged(ev, 120)
        self.assertFalse(j["checks"][2]["ok"])
        self.assertNotEqual(j["status"], "通过")

    def test_small_sample_cannot_pass(self):
        s, j = self.judged(self.edge_events(0.02, days=20, per_day=2), 20)
        self.assertEqual(j["status"], "样本不足")
        self.assertFalse(j["passed"])

    def test_empty(self):
        self.assertEqual(sc.judge(sc.summarize([], "primary", self.COST, 1, (T0, T0 + DAY)), self.COST)["status"], "样本不足")


# ---------------------------------------------------------------- 端到端：功效与零假设
def planted_momentum_universe(n=12, days=330, seed=0):
    """每个币有持续 28 天的 ±1.2%/天漂移（周期错开）：7 日动量应当能预测接下来 7 天。"""
    r = random.Random(seed)
    out = {}
    for k in range(n):
        sign, left, p, c = r.choice((-1, 1)), r.randint(1, 28), 100.0, []
        for _ in range(days):
            if left == 0:
                sign, left = -sign if r.random() < 0.7 else sign, 28
            left -= 1
            p *= math.exp(sign * 0.012 + 0.01 * r.gauss(0, 1))
            c.append(p)
        out[f"P{k:02d}USDT"] = c
    return out


def make_loader(daily_closes, seed):
    """日线用给定序列；4h / 1h 用独立的零漂移随机游走（候选 1B / 2 在这里没有优势）。"""
    def loader(sym, interval, start_ms):
        n = {"1d": len(daily_closes[sym]), "4h": 6 * len(daily_closes[sym]), "1h": 24 * len(daily_closes[sym])}[interval]
        ms = sc.BAR_MS[interval]
        if interval == "1d":
            return bars_from_closes(daily_closes[sym], DAY, T0)
        bars = walk(n, ms, hash((sym, interval, seed)) % 10_000, t0=T0)
        return [b for b in bars if b["time"] >= start_ms]
    return loader


class EndToEndTests(unittest.TestCase):
    def run_screen(self, closes, days=270, seed=0):
        end = T0 + len(next(iter(closes.values()))) * DAY
        return sc.run(list(closes), days, loader=make_loader(closes, seed), now_ms=end)

    def test_planted_edge_is_detected(self):
        rep = self.run_screen(planted_momentum_universe())
        self.assertTrue(rep["ok"], rep)
        c3 = next(c for c in rep["candidates"] if c["name"].startswith("C3"))
        self.assertEqual(c3["status"], "通过", c3)
        self.assertIn(c3["name"], rep["verdict"]["passed"])
        self.assertFalse(rep["verdict"]["stop_rule"])
        self.assertIn("下一关", rep["verdict"]["text"])

    def test_pure_noise_passes_nothing_and_triggers_the_stop_rule(self):
        for seed in (1, 2, 3):
            closes = {f"N{k:02d}USDT": [b["close"] for b in walk(330, DAY, seed * 100 + k)] for k in range(12)}
            rep = self.run_screen(closes, seed=seed)
            self.assertTrue(rep["ok"], rep)
            self.assertEqual(rep["verdict"]["passed"], [], (seed, [(c["name"], c["status"], c["primary"].get("t_net")) for c in rep["candidates"]]))
            self.assertTrue(rep["verdict"]["stop_rule"])
            self.assertIn("先停下", rep["verdict"]["text"])
            self.assertIn("不要上实盘", rep["verdict"]["text"])

    def test_report_shape(self):
        rep = self.run_screen(planted_momentum_universe(seed=5))
        self.assertEqual(rep["definition_hash"], sc.DEFINITION_HASH)
        self.assertEqual(rep["cost_round_trip_pct"], 0.14)
        self.assertEqual([c["name"] for c in rep["candidates"]], list(sc.CANDIDATES))
        self.assertTrue(rep["limitations"])
        for c in rep["candidates"]:
            self.assertIn(c["status"], ("通过", "未通过", "样本不足"))
            self.assertTrue(c["informational"])

    def test_too_few_coins_or_short_history_is_reported_not_crashed(self):
        few = planted_momentum_universe(n=6)
        rep = self.run_screen(few)
        self.assertFalse(rep["ok"])
        self.assertIn("可用币太少", rep["reason"])
        short = {f"S{k}USDT": [b["close"] for b in walk(100, DAY, k)] for k in range(12)}
        rep = self.run_screen(short)
        self.assertFalse(rep["ok"])
        self.assertEqual(len(rep["skipped"]), 12)

    def test_a_failing_symbol_is_skipped_not_fatal(self):
        closes = planted_momentum_universe(n=13)
        base = make_loader(closes, 0)
        bad = sorted(closes)[0]
        def loader(sym, itv, start):
            if sym == bad:
                raise RuntimeError("OKX 超时")
            return base(sym, itv, start)
        end = T0 + 330 * DAY
        rep = sc.run(list(closes), 270, loader=loader, now_ms=end)
        self.assertTrue(rep["ok"])
        self.assertEqual([s["symbol"] for s in rep["skipped"]], [bad])
        self.assertNotIn(bad, rep["symbols"])


class LoaderMappingTests(unittest.TestCase):
    def test_daily_history_uses_utc_day_boundary(self):
        seen = {}
        def fake(path, params):
            seen.update(params)
            return []
        with mock.patch.object(market_router, "get_instrument", return_value={"instId": "A-USDT-SWAP"}), \
                mock.patch.object(market_router, "_get_retry", side_effect=fake):
            market_router.get_history_candles("AUSDT", "1d", 0)
        self.assertEqual(seen["bar"], "1Dutc")


# ---------------------------------------------------------------- 接口
class _Base(unittest.TestCase):
    setUp, tearDown = p1.WebhookGateTests.setUp, p1.WebhookGateTests.tearDown


class EndpointTests(_Base):
    def setUp(self):
        super().setUp()
        os.environ["NEXUS_ADMIN_TOKEN"] = "tok"
        main._BACKTEST.update(running=False, progress=None)
        main._BACKTEST.pop("screener", None)
        self.syms = [f"S{k:02d}USDT" for k in range(12)]

    def tearDown(self):
        main._BACKTEST.update(running=False, progress=None)
        main._BACKTEST.pop("screener", None)
        os.environ.pop("NEXUS_ADMIN_TOKEN", None)
        super().tearDown()

    def call(self, payload=None, token="tok"):
        with mock.patch.object(main.threading, "Thread") as th:
            res = main.screener_run(payload or {"symbols": self.syms, "days": 300}, token)
        return res, th

    def test_auth_and_validation(self):
        self.assertEqual(self.call(token="bad")[0].status_code, 401)
        self.assertEqual(self.call({"symbols": self.syms, "days": 30})[0].status_code, 400)
        self.assertEqual(self.call({"symbols": self.syms[:5], "days": 300})[0].status_code, 400)  # 动量至少 10 个币
        self.assertEqual(self.call({"symbols": "x", "days": 300})[0].status_code, 400)

    def test_starts_once_and_conflicts_while_running(self):
        res, th = self.call()
        self.assertTrue(res["ok"]); th.assert_called_once()
        self.assertEqual(res["run_number"], 1)
        res2, th2 = self.call()
        self.assertEqual(res2.status_code, 409)
        th2.assert_not_called()

    def test_refuses_when_definition_not_frozen(self):
        with mock.patch.object(sc, "FROZEN_HASH", "x"):
            res, th = self.call()
        self.assertEqual(res.status_code, 500)
        th.assert_not_called()

    def test_job_persists_report_and_second_run_gets_a_warning(self):
        fake = {"ok": True, "generated_at": "2026-01-01T00:00:00+00:00", "definition_hash": sc.DEFINITION_HASH,
                "days": 300, "candidates": [], "verdict": {"passed": [], "stop_rule": True, "text": "先停下"}}
        main._BACKTEST["running"] = True
        with mock.patch.object(sc, "run", return_value=fake):
            main._screener_job(self.syms, 300)
        self.assertFalse(main._BACKTEST["running"])
        out = main.screener_report()
        self.assertEqual(out["report"]["verdict"]["text"], "先停下")
        self.assertEqual(len(out["history"]), 1)
        self.assertTrue(out["frozen_ok"])
        main._BACKTEST.pop("screener", None)
        self.assertEqual(main.screener_report()["report"]["verdict"]["text"], "先停下")  # 重启后从数据库读
        res, _ = self.call()
        self.assertEqual(res["run_number"], 2)
        self.assertIn("重复", res["warning"])

    def test_job_reports_errors_and_releases_the_lock(self):
        main._BACKTEST["running"] = True
        with mock.patch.object(sc, "run", side_effect=RuntimeError("boom")):
            main._screener_job(self.syms, 300)
        self.assertFalse(main._BACKTEST["running"])
        self.assertIn("boom", main.screener_report()["error"])


if __name__ == "__main__":
    unittest.main()
