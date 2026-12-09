"""v2.0 阶段 5/6：策略竞争、自动淘汰、晋级门槛、实盘安全（全部离线）。"""
import json, os, sys, tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
import market_router, strategies, strategy_backtest, strategy_lab
import main
from test_v200_p3 import series


# ---------------------------------------------------------------- 策略规则（直接喂指标上下文，规则本身是确定的）
def bar(o, c, h=None, l=None, v=100.0):
    return {"open": o, "close": c, "high": h if h is not None else max(o, c) * 1.001,
            "low": l if l is not None else min(o, c) * 0.999, "volume": v}


class StrategyRuleTests(unittest.TestCase):
    def test_breakout_long_needs_volume_trend_and_not_overheated(self):
        h1 = [bar(100, 100)] * 80 + [bar(100, 101.5)]
        x = {"trend4": "LONG", "rsi": 60, "vol": 2.0, "price": 101.5}
        self.assertEqual(strategies.trend_breakout(h1, [], x)[0], "LONG")
        self.assertIsNone(strategies.trend_breakout(h1, [], {**x, "vol": 1.0}))
        self.assertIsNone(strategies.trend_breakout(h1, [], {**x, "rsi": 80}))
        self.assertIsNone(strategies.trend_breakout(h1, [], {**x, "trend4": "SHORT"}))
        self.assertIsNone(strategies.trend_breakout(h1, [], {**x, "trend4": None}))

    def test_breakout_short_mirrors(self):
        h1 = [bar(100, 100)] * 80 + [bar(100, 98.5)]
        x = {"trend4": "SHORT", "rsi": 40, "vol": 2.0, "price": 98.5}
        self.assertEqual(strategies.trend_breakout(h1, [], x)[0], "SHORT")
        self.assertIsNone(strategies.trend_breakout(h1, [], {**x, "rsi": 20}))

    def test_pullback_long_requires_touch_and_bullish_confirm(self):
        x = {"trend4": "LONG", "e20": 100.0, "e50": 98.0, "rsi": 50, "atr": 1.0, "price": 100.5}
        h1 = [bar(102, 101)] * 4 + [bar(100.1, 100.5, l=100.0)]
        self.assertEqual(strategies.pullback_confirm(h1, [], x)[0], "LONG")
        self.assertIsNone(strategies.pullback_confirm([bar(102, 101)] * 4 + [bar(100.6, 100.5, l=100.0)], [], x))  # 阴线
        self.assertIsNone(strategies.pullback_confirm([bar(103, 103, l=102.9)] * 5, [], {**x, "price": 103.0}))  # 没回踩
        self.assertIsNone(strategies.pullback_confirm(h1, [], {**x, "price": 99.0}))  # 还在 EMA20 下方

    def test_momentum_long_and_trend_veto(self):
        c1 = [100.0] * 50 + [100 * 1.01 ** i for i in range(1, 16)]
        x = {"c1": c1, "e20": 105.0, "e50": 103.0, "rsi": 62, "vol": 1.2, "price": 116.0, "trend4": "LONG"}
        self.assertEqual(strategies.momentum([], [], x)[0], "LONG")
        self.assertIsNone(strategies.momentum([], [], {**x, "trend4": "SHORT"}))  # 4h 反向不做
        self.assertIsNone(strategies.momentum([], [], {**x, "rsi": 80}))
        self.assertIsNone(strategies.momentum([], [], {**x, "vol": 0.5}))

    def test_range_reversal_only_in_range_market(self):
        flat4 = [{"open": 100 + (i % 2) * 0.1, "close": 100 - (i % 2) * 0.1, "high": 101, "low": 99, "volume": 1}
                 for i in range(60)]
        c1 = [100 + (0.1 if i % 2 else -0.1) for i in range(19)] + [95.0]
        h1 = [bar(c, c) for c in c1[:-1]] + [bar(94.5, 95.0)]
        x = {"c1": c1, "rsi": 25, "price": 95.0}
        self.assertEqual(strategies.range_reversal(h1, flat4, x)[0], "LONG")
        trending4 = [{"open": 100 * 1.01 ** i, "close": 100 * 1.01 ** (i + 1), "high": 100 * 1.01 ** (i + 1) * 1.001,
                      "low": 100 * 1.01 ** i * 0.999, "volume": 1} for i in range(60)]
        self.assertIsNone(strategies.range_reversal(h1, trending4, x))  # 有趋势不做反转
        self.assertIsNone(strategies.range_reversal(h1, flat4, {**x, "rsi": 45}))  # 没超卖

    def test_evaluate_drops_conflicting_directions(self):
        data = series(300, 3)
        h1, h4 = data["h1"][-120:], data["h4"][-120:]
        up = lambda *a: ("LONG", "x")
        down = lambda *a: ("SHORT", "y")
        with mock.patch.dict(strategies.RULES, {"trend_breakout": up, "momentum": down}):
            self.assertEqual(strategies.evaluate(h1, h4, ["trend_breakout", "momentum"]), [])
        with mock.patch.dict(strategies.RULES, {"trend_breakout": up, "momentum": up}):
            got = strategies.evaluate(h1, h4, ["trend_breakout", "momentum"])
            self.assertEqual({s["strategy"] for s in got}, {"trend_breakout", "momentum"})
        self.assertEqual(strategies.evaluate(h1[:10], h4, ["momentum"]), [])  # 数据不足不出信号


# ---------------------------------------------------------------- 统计 / 淘汰 / 晋级门槛
def t(net, i, notional=0.0, r=None):
    return {"net": net, "r": net if r is None else r, "notional": notional, "closed_at": f"2026-01-01T{i // 60:02d}:{i % 60:02d}:00"}


class StrategyLabTests(unittest.TestCase):
    def test_stats_pf_drawdown_streak(self):
        s = strategy_lab.stats([t(2, 0), t(-1, 1), t(-1, 2), t(1, 3)], capital=10.0)
        self.assertEqual(s["trades"], 4)
        self.assertAlmostEqual(s["profit_factor"], 1.5)
        self.assertEqual(s["loss_streak"], 0)
        self.assertAlmostEqual(s["max_drawdown_pct"], round(2 / 12 * 100, 3))
        self.assertEqual(strategy_lab.stats([t(1, 0), t(-1, 1), t(-1, 2)], 10.0)["loss_streak"], 2)

    def test_slippage_is_charged_per_trade(self):
        base = strategy_lab.stats([t(1.0, 0, notional=100.0)], 10.0, 0.0)["net_usdt"]
        adj = strategy_lab.stats([t(1.0, 0, notional=100.0)], 10.0, 0.0002)["net_usdt"]
        self.assertAlmostEqual(base - adj, 0.04)

    def test_empty_and_all_wins(self):
        self.assertEqual(strategy_lab.stats([], 10.0)["profit_factor"], 0.0)
        self.assertEqual(strategy_lab.stats([t(1, 0)], 10.0)["profit_factor"], 999.0)

    def test_pause_on_loss_streak_drawdown_and_weak_window(self):
        self.assertIn("连续亏损", strategy_lab.pause_reason([t(-0.01, i) for i in range(6)], 15.0))
        self.assertIsNone(strategy_lab.pause_reason([t(-0.01, i) for i in range(5)], 15.0))
        self.assertIn("回撤", strategy_lab.pause_reason([t(5, 0), t(-3, 1)], 15.0))
        mixed = [t(1.0, 2 * i) for i in range(10)] + []
        weak = [t(0.1, 0)] + [x for i in range(10) for x in (t(-0.3, 2 * i + 1), t(0.1, 2 * i + 2))]
        self.assertIn("最近 20 笔", strategy_lab.pause_reason(weak, 1000.0))
        self.assertIsNone(strategy_lab.pause_reason(mixed, 15.0))

    def test_promotion_requires_every_check(self):
        good = {"trades": 100, "profit_factor": 1.4, "max_drawdown_pct": 8.0}
        bt = {"passed": True, "result": "通过", "generated_at": "x"}
        self.assertTrue(strategy_lab.promotion_checks(good, bt, "ACTIVE")["eligible"])
        self.assertFalse(strategy_lab.promotion_checks(good, None, "ACTIVE")["eligible"])
        self.assertFalse(strategy_lab.promotion_checks(good, {**bt, "passed": False}, "ACTIVE")["eligible"])
        self.assertFalse(strategy_lab.promotion_checks({**good, "trades": 99}, bt, "ACTIVE")["eligible"])
        self.assertFalse(strategy_lab.promotion_checks({**good, "profit_factor": 1.29}, bt, "ACTIVE")["eligible"])
        self.assertFalse(strategy_lab.promotion_checks({**good, "max_drawdown_pct": 12.1}, bt, "ACTIVE")["eligible"])
        self.assertFalse(strategy_lab.promotion_checks(good, bt, "PAUSED")["eligible"])
        self.assertEqual(strategy_lab.promotion_checks(good, bt, "ACTIVE")["total"], 6)

    def test_thresholds_can_be_read_from_env_but_garbage_falls_back(self):
        with mock.patch.dict(os.environ, {"PROMOTE_MIN_TRADES": "abc", "PROMOTE_MIN_PF": "nan"}):
            c = strategy_lab.criteria()
        self.assertEqual((c["min_trades"], c["min_profit_factor"]), (100, 1.30))

    def test_priority_gives_thin_strategies_the_slots(self):
        sigs = [{"strategy": "momentum", "symbol": "A"}, {"strategy": "range_reversal", "symbol": "B"}]
        got = strategy_lab.priority({"momentum": 40, "range_reversal": 3}, sigs)
        self.assertEqual(got[0]["strategy"], "range_reversal")


# ---------------------------------------------------------------- 回测
class StrategyBacktestTests(unittest.TestCase):
    def test_build_signals_shape_and_no_lookahead_keys(self):
        data = {"BTCUSDT": series(900, 1), "AAAUSDT": series(900, 2)}
        sigs = strategy_backtest.build_signals(data)
        self.assertEqual(set(sigs), set(strategies.RULES))
        fired = {n: sum(len(v) for v in per.values()) for n, per in sigs.items()}
        # v2.0.0-p6：四个策略都必须真的出过信号，不能空转。原来只断言了
        # momentum / pullback_confirm（恰好是触发最多的两个），trend_breakout
        # 和 range_reversal 即使一次都不触发测试也会通过；range_reversal 在
        # 阈值修正前每 2000 根 K 线只触发 0~1 次。当前固定种子数据上的实测：
        # trend_breakout 11、pullback_confirm 226、momentum 94、range_reversal 9。
        for name in strategies.RULES:
            self.assertGreater(fired[name], 0, f"{name} 一次都没触发：{fired}")
        self.assertGreaterEqual(fired["range_reversal"], 5, fired)
        self.assertGreaterEqual(fired["trend_breakout"], 5, fired)
        for per in sigs.values():
            for now, rows in per.items():
                self.assertEqual(now % strategy_backtest.H1, 0)
                for r in rows:
                    self.assertIn(r["direction"], ("LONG", "SHORT"))
                    self.assertEqual(r["score"], strategies.NEUTRAL_SCORE)
                    self.assertGreater(r["atr"], 0)

    def test_run_reports_verdict_per_strategy(self):
        data = {"BTCUSDT": series(2000, 1), "AAAUSDT": series(2000, 2)}
        rep = strategy_backtest.run(data, 1000.0)
        self.assertTrue(rep["ok"], rep)
        self.assertEqual(set(rep["strategies"]), set(strategies.RULES))
        self.assertGreater(sum(v["in_sample"]["trades"] + v["out_of_sample"]["trades"]
                               for v in rep["strategies"].values()), 0)  # 回测真的成交过
        # v2.0.0-p6：每个策略自己都必须成交过，不能只靠总数掩盖某个策略
        # 全程 0 成交（阈值修正前 range_reversal 在回测里就是 0 笔）。
        # 当前固定种子数据上的实测（样本内 + 样本外）：trend_breakout 25、
        # pullback_confirm 109、momentum 70、range_reversal 16。
        for name, v in rep["strategies"].items():
            total = v["in_sample"]["trades"] + v["out_of_sample"]["trades"]
            self.assertGreater(total, 0, f"{name} 在回测里 0 成交")
            self.assertGreater(v["in_sample"]["trades"], 0, name)
            self.assertGreater(v["out_of_sample"]["trades"], 0, name)
        for v in rep["strategies"].values():
            self.assertIn(v["result"], ("通过", "未通过", "样本不足"))
            self.assertEqual(v["passed"], v["result"] == "通过")
        self.assertTrue(rep["limitations"])

    def test_run_refuses_thin_history(self):
        self.assertFalse(strategy_backtest.run({"BTCUSDT": series(120, 1)}, 1000.0)["ok"])


# ---------------------------------------------------------------- 与 main 集成（临时 SQLite）
class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [
            mock.patch.object(main, "PAPER_DB_PATH", os.path.join(self.tmp.name, "p5.db")),
            mock.patch.object(main, "AI_SETTINGS_PATH", Path(self.tmp.name) / "settings.json"),
            mock.patch.dict(os.environ, {"NEXUS_ADMIN_TOKEN": "tok"}),
        ]
        for p in self.patches:
            p.start()
        for k in ("LIVE_TRADING", "DRY_RUN", "LIVE_REQUIRE_APPROVED", "OKX_API_KEY", "OKX_API_SECRET", "OKX_API_PASSPHRASE"):
            os.environ.pop(k, None)
        main._LIVE_ENABLED, main._ENTRIES_HALTED = False, False
        main._LAB.update(backtest_report=None, last_result=None, last_error=None)
        main._BACKTEST.pop("report", None)
        main._paper_init()

    def tearDown(self):
        main._ENTRIES_HALTED, main._LIVE_ENABLED = False, False
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def insert_closed(self, strategy, net, i, symbol="AAAUSDT"):
        sid = f"t-{strategy}-{i}"
        closed = (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=i)).isoformat()
        with main._paper_connect() as conn:
            conn.execute("INSERT INTO paper_signals VALUES(?,?,?,?,?,?,?)",
                         (sid, symbol, "LONG", json.dumps({"strategy": strategy, "signal_score": 70}), "opened", None, closed))
            conn.execute("""INSERT INTO paper_positions(signal_id,symbol,side,entry,stop,tp1,tp2,quantity,remaining_qty,
                tp1_done,status,realized_pnl,fees_paid,opened_at,closed_at,last_price,preview_json)
                VALUES(?,?,?,?,?,?,?,?,?,0,'CLOSED',?,0,?,?,?,?)""",
                         (sid, symbol, "LONG", 100.0, 98.0, 102.0, 104.0, 1.0, 0.0, net,
                          closed, closed, 100.0,
                          json.dumps({"risk_usdt": 1.0, "initial_stop": 98.0, "seen_high": 101.0, "seen_low": 99.0})))
            conn.commit()

    def state(self, name):
        return main._strategy_states()[name]["status"]

    def act(self, name, action, token="tok"):
        res = main.strategies_action({"strategy": name, "action": action}, token)
        return (res.status_code, json.loads(res.body)) if hasattr(res, "status_code") else (200, res)


class LedgerAttributionTests(_Base):
    def test_trade_record_carries_strategy_and_notional(self):
        self.insert_closed("momentum", 1.0, 1)
        self.insert_closed("workbench", -1.0, 2)
        with main._paper_connect() as conn:  # 升级前的信号没有 strategy 字段 → 归 workbench
            conn.execute("UPDATE paper_signals SET payload_json=? WHERE signal_id=?", ("{}", "t-workbench-2"))
            conn.commit()
        tr = main._strategy_trades()
        self.assertEqual(len(tr["momentum"]), 1)
        self.assertEqual(len(tr["workbench"]), 1)
        self.assertAlmostEqual(tr["momentum"][0]["notional"], 100.0)

    def test_lab_open_writes_tagged_paper_position_only(self):
        rules = {"instId": "AAA-USDT-SWAP", "ctVal": 1.0, "ctValCcy": "AAA", "baseCcy": "AAA",
                 "lotSz": 0.01, "minSz": 0.01, "tickSz": 0.0001, "ctMult": 1.0}
        sig = {"strategy": "momentum", "symbol": "AAAUSDT", "side": "LONG", "reason": "r", "atr": 0.2, "bar": 123}
        with mock.patch.object(market_router, "get_instrument", return_value={"instId": "AAA-USDT-SWAP"}), \
                mock.patch.object(market_router, "instrument_size_rules", return_value=rules), \
                mock.patch.object(main, "_okx_call") as okx, \
                mock.patch.object(main, "MARGIN_BUFFER", 1.0):
            # v2.0.0-p14：lab 预览 10x、保证金 ≈ 本金 15U，平账上 1.05 缓冲
            # 会拦住首单；这里把缓冲 patch 成 1.0，只测 lab 归属打标。
            res = main._lab_open(sig, 10.0)
            again = main._lab_open(sig, 10.0)  # 同一根 K 线重复信号 → 持久化去重
        okx.assert_not_called()
        self.assertTrue(res["opened"], res)
        self.assertFalse(again["opened"])
        with main._paper_connect() as conn:
            row = conn.execute("SELECT payload_json FROM paper_signals WHERE signal_id=?", (res["signal_id"],)).fetchone()
            pos = conn.execute("SELECT preview_json FROM paper_positions WHERE signal_id=?", (res["signal_id"],)).fetchone()
        self.assertEqual(json.loads(row["payload_json"])["strategy"], "momentum")
        self.assertEqual(json.loads(pos["preview_json"])["risk_model"], "v2")

    def test_lab_open_rejects_without_price(self):
        sig = {"strategy": "momentum", "symbol": "AAAUSDT", "side": "LONG", "reason": "r", "atr": 0.2, "bar": 1}
        self.assertFalse(main._lab_open(sig, None)["opened"])


class AutoPauseAndPromotionTests(_Base):
    def test_loss_streak_pauses_and_resume_only_counts_new_trades(self):
        for i in range(6):
            self.insert_closed("momentum", -0.01, i)
        changed = main._strategy_autopause()
        self.assertEqual([c["strategy"] for c in changed], ["momentum"])
        self.assertEqual(self.state("momentum"), "PAUSED")
        self.assertEqual(self.state("trend_breakout"), "ACTIVE")
        self.assertEqual(main._strategy_autopause(), [])  # 已暂停的不重复处理
        self.assertEqual(self.act("momentum", "resume")[0], 200)
        self.assertEqual(self.state("momentum"), "ACTIVE")
        self.assertEqual(main._strategy_autopause(), [])  # 老的连亏不再触发，只看恢复之后的新交易
        with main._paper_connect() as conn:
            events = [r["event"] for r in conn.execute("SELECT event FROM paper_events").fetchall()]
        self.assertIn("STRATEGY_PAUSED", events)
        self.assertIn("STRATEGY_RESUMED", events)

    def test_paused_strategy_is_skipped_by_scan(self):
        for n in strategy_lab.LAB:
            main._set_strategy_state(n, "PAUSED", "x")
        with mock.patch.object(main, "_entries_blocked", return_value=None):
            res = main._lab_scan_once(1)
        self.assertEqual(res["skipped"], "四个策略都已暂停")

    def test_scan_opens_in_priority_order_and_respects_pause(self):
        h = series(300, 5)
        hits = lambda name: (lambda h1, h4, x: ("LONG", "t"))
        tick = {"AAAUSDT": {"last": "10"}, "BBBUSDT": {"last": "10"}}
        called = []
        with mock.patch.object(main, "_entries_blocked", return_value=None), \
                mock.patch.object(market_router, "get_liquid_universe", return_value=[{"symbol": "AAAUSDT"}, {"symbol": "BBBUSDT"}]), \
                mock.patch.object(market_router, "get_tickers", return_value=tick), \
                mock.patch.object(market_router, "cached_candles", side_effect=lambda s, i, l=100: h["h1"] if i == "1h" else h["h4"]), \
                mock.patch.dict(strategies.RULES, {n: hits(n) for n in strategies.RULES}), \
                mock.patch.object(main, "_lab_open", side_effect=lambda sig, px: called.append((sig["strategy"], sig["symbol"])) or {"opened": True, "reason": None}):
            main._set_strategy_state("momentum", "PAUSED", "x")
            for k in range(30):  # momentum 之外的策略里，trend_breakout 笔数最多
                self.insert_closed("trend_breakout", 0.01 if k % 2 else -0.01, k)
            res = main._lab_scan_once(1)
        self.assertNotIn("momentum", {c[0] for c in called})
        self.assertEqual(res["signals"], 6)  # 3 个未暂停策略 × 2 个币
        self.assertEqual(called[0][0], "pullback_confirm")  # 笔数最少的先拿仓位（并列按名称）
        self.assertEqual(called[-1][0], "trend_breakout")  # 笔数最多的排最后

    def _make_eligible(self, name):
        pattern = [1.0, 1.0, -1.0, 1.0, -1.0]  # 60 赢 40 亏，没有连亏
        for i in range(100):
            self.insert_closed(name, pattern[i % 5], i)
        main._LAB["backtest_report"] = {"generated_at": "2026-01-01T00:00:00+00:00",
                                        "strategies": {name: {"passed": True, "result": "通过"}}}

    def test_approve_blocked_until_all_checks_pass_then_revoke(self):
        code, body = self.act("trend_breakout", "approve")
        self.assertEqual(code, 409)
        self.assertIn("未满足晋级门槛", body["reason"])
        self.assertEqual(self.state("trend_breakout"), "ACTIVE")
        self._make_eligible("trend_breakout")
        row = next(r for r in main._strategies_report()["strategies"] if r["strategy"] == "trend_breakout")
        self.assertTrue(row["promotion"]["eligible"], row["promotion"])
        self.assertEqual(self.act("trend_breakout", "approve", token="wrong")[0], 401)
        self.assertEqual(self.act("trend_breakout", "approve")[0], 200)
        self.assertEqual(self.state("trend_breakout"), "LIVE_CANDIDATE")
        self.assertIsNotNone(main._strategy_states()["trend_breakout"]["approved_at"])
        self.assertEqual(self.act("trend_breakout", "revoke")[0], 200)
        self.assertEqual(self.state("trend_breakout"), "ACTIVE")
        self.assertIsNone(main._strategy_states()["trend_breakout"]["approved_at"])

    def test_candidate_that_goes_bad_is_demoted(self):
        self._make_eligible("trend_breakout")
        self.act("trend_breakout", "approve")
        for i in range(100, 106):
            self.insert_closed("trend_breakout", -0.01, i)
        main._strategy_autopause()
        self.assertEqual(self.state("trend_breakout"), "PAUSED")
        self.assertIsNone(main._strategy_states()["trend_breakout"]["approved_at"])

    def test_bad_action_and_resume_guard(self):
        self.assertEqual(self.act("nope", "approve")[0], 400)
        self.assertEqual(self.act("momentum", "explode")[0], 400)
        self.assertEqual(self.act("momentum", "resume")[0], 409)  # 没暂停不能恢复
        self.assertEqual(self.act("momentum", "revoke")[0], 409)

    def test_live_requires_approved_workbench(self):
        self.assertIn("不是已批准", main._live_promotion_problem("workbench"))
        main._set_strategy_state("workbench", "LIVE_CANDIDATE", "x")
        self.assertIsNone(main._live_promotion_problem("workbench"))
        main._set_strategy_state("workbench", "PAUSED", "x")
        self.assertIsNotNone(main._live_promotion_problem("workbench"))
        with mock.patch.dict(os.environ, {"LIVE_REQUIRE_APPROVED": "false"}):
            self.assertIsNone(main._live_promotion_problem("workbench"))

    def test_report_shape(self):
        rep = main._strategies_report()
        self.assertTrue(rep["ok"])
        self.assertEqual([r["strategy"] for r in rep["strategies"]], strategy_lab.ALL)
        self.assertTrue(all(r["promotion"]["total"] == 6 for r in rep["strategies"]))
        self.assertEqual(main.strategies_status()["ok"], True)


class HaltAndEmergencyTests(_Base):
    def test_halt_blocks_entries_and_survives_restart(self):
        with mock.patch.object(market_router, "get_tickers", return_value={"X": {}}):
            self.assertIsNone(main._entries_blocked())
            self.assertEqual(main.halt({"halted": True}, "wrong").status_code, 401)
            self.assertEqual(main.halt({"halted": "yes"}, "tok").status_code, 400)
            self.assertTrue(main.halt({"halted": True}, "tok")["entries_halted"])
            self.assertIn("手动停止", main._entries_blocked())
            main._ENTRIES_HALTED = False  # 模拟重启：内存没了，数据库还在
            main._load_halt()
            self.assertTrue(main._ENTRIES_HALTED)
            self.assertIn("手动停止", main._entries_blocked())
            self.assertFalse(main.halt({"halted": False}, "tok")["entries_halted"])
            self.assertIsNone(main._entries_blocked())

    def test_blocked_on_market_or_db_failure(self):
        with mock.patch.object(market_router, "get_tickers", side_effect=RuntimeError("down")):
            self.assertIn("行情异常", main._entries_blocked())
        with mock.patch.object(market_router, "get_tickers", return_value={}):
            self.assertIn("行情为空", main._entries_blocked())
        with mock.patch.object(market_router, "get_tickers", return_value={"X": {}}), \
                mock.patch.object(main, "_paper_db_connected", return_value=False):
            self.assertIn("数据库", main._entries_blocked())

    def test_scan_does_nothing_when_halted(self):
        with mock.patch.object(main, "_entries_blocked", return_value="已手动停止"), \
                mock.patch.object(main, "_lab_open") as op:
            res = main._lab_scan_once(1)
        op.assert_not_called()
        self.assertEqual(res["skipped"], "已手动停止")

    def test_webhook_stops_before_dedup_when_halted(self):
        os.environ["SIGNAL_WEBHOOK_SECRET"] = "s"

        class Req:
            headers = {"x-webhook-secret": "s"}
        payload = {"symbol": "AAAUSDT", "direction": "long", "price": 10, "source": "trend-workbench", "id": "halt-1",
                   "ts": datetime.now(timezone.utc).isoformat()}
        main._WEBHOOK_SEEN_IDS.pop("halt-1", None)
        with mock.patch.object(market_router, "get_instrument", return_value={"instId": "AAA-USDT-SWAP"}), \
                mock.patch.object(main, "_entries_blocked", return_value="已手动停止新开仓"):
            res = main.webhook_signal(Req(), payload)
        self.assertFalse(res["accepted"])
        self.assertEqual(res["gate"], "halt")
        self.assertNotIn("halt-1", main._WEBHOOK_SEEN_IDS)  # 恢复后同一信号还能重推

    def _open_paper(self, sid="e1", symbol="AAAUSDT"):
        main._paper_open_from_webhook({"signal_id": sid, "symbol": symbol, "direction": "LONG", "strategy": "momentum"},
                                      {"entry": 100, "stop": 98, "tp1": 102, "tp2": 104, "quantity": 1,
                                       "risk_usdt": 2.0, "initial_stop": 98})

    def test_emergency_close_paper(self):
        self._open_paper()
        bad = {"scope": "paper"}
        self.assertEqual(main.emergency_close(bad, "tok").status_code, 400)  # 没 confirm
        self.assertEqual(main.emergency_close({"confirm": True, "scope": "paper"}, "x").status_code, 401)
        with mock.patch.object(market_router, "get_tickers", return_value={"AAAUSDT": {"last": "99"}}):
            res = main.emergency_close({"confirm": True, "scope": "paper"}, "tok")
        self.assertTrue(res["ok"])
        self.assertTrue(res["entries_halted"])
        self.assertEqual(res["paper_closed"][0]["exit"], 99.0)
        self.assertNotIn("live", res)
        with main._paper_connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM paper_positions WHERE status='OPEN'").fetchone()["n"], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM paper_events WHERE event='EMERGENCY_CLOSE'").fetchone()["n"], 1)
        self.assertEqual(self.state("momentum"), "ACTIVE")  # 不动策略状态

    def test_emergency_close_live_closes_positions_and_cancels_algos(self):
        os.environ.update(OKX_API_KEY="k", OKX_API_SECRET="s", OKX_API_PASSPHRASE="p")
        calls = []
        held = [{"instId": "BTC-USDT-SWAP", "pos": "2", "posSide": "net", "mgnMode": "isolated"},
                {"instId": "ETH-USDT-SWAP", "pos": "-1", "posSide": "short", "mgnMode": "cross"},
                {"instId": "SOL-USDT-SWAP", "pos": "0", "posSide": "net", "mgnMode": "isolated"}]

        def fake(method, path, params=None, body=None):
            calls.append((method, path, body))
            if path == "/api/v5/account/positions":
                still = [] if any(c[1] == "/api/v5/trade/close-position" for c in calls) else held
                return {"code": "0", "data": still}
            if path == "/api/v5/trade/orders-algo-pending":
                return {"code": "0", "data": [{"algoId": "a1", "instId": "BTC-USDT-SWAP"}, {"algoId": "a2", "instId": "ETH-USDT-SWAP"}]}
            return {"code": "0", "data": [{"sCode": "0"}]}
        with mock.patch.object(main, "_okx_call", side_effect=fake), \
                mock.patch.object(market_router, "get_tickers", return_value={}):
            res = main.emergency_close({"confirm": True, "scope": "all"}, "tok")
        closes = [c[2] for c in calls if c[1] == "/api/v5/trade/close-position"]
        self.assertEqual([c["instId"] for c in closes], ["BTC-USDT-SWAP", "ETH-USDT-SWAP"])  # 0 仓位的不平
        self.assertNotIn("posSide", closes[0])
        self.assertEqual(closes[1]["posSide"], "short")
        self.assertEqual(closes[1]["mgnMode"], "cross")
        self.assertTrue(all(c["autoCxl"] for c in closes))
        cancelled = [c[2] for c in calls if c[1] == "/api/v5/trade/cancel-algos"]
        self.assertEqual(len(cancelled[0]), 2)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["live"]["remaining"], [])
        self.assertTrue(res["entries_halted"])

    def test_emergency_close_live_reports_failures_not_success(self):
        os.environ.update(OKX_API_KEY="k", OKX_API_SECRET="s", OKX_API_PASSPHRASE="p")

        def fake(method, path, params=None, body=None):
            if path == "/api/v5/account/positions":
                return {"code": "0", "data": [{"instId": "BTC-USDT-SWAP", "pos": "2", "posSide": "net"}]}
            if path == "/api/v5/trade/close-position":
                return {"code": "1", "msg": "boom", "data": []}
            return {"code": "0", "data": []}
        with mock.patch.object(main, "_okx_call", side_effect=fake), mock.patch.object(market_router, "get_tickers", return_value={}):
            res = main.emergency_close({"confirm": True, "scope": "all"}, "tok")
        self.assertFalse(res["ok"])
        self.assertEqual(res["live"]["remaining"], ["BTC-USDT-SWAP"])
        self.assertTrue(res["live"]["errors"])

    def test_emergency_close_live_without_credentials_does_nothing(self):
        with mock.patch.object(main, "_okx_call") as okx, mock.patch.object(market_router, "get_tickers", return_value={}):
            res = main.emergency_close({"confirm": True, "scope": "all"}, "tok")
        okx.assert_not_called()
        self.assertFalse(res["live"]["attempted"])


class LiveSafetyTests(_Base):
    def test_perm_check(self):
        self.assertIsNone(main._okx_perm_problem({"perm": "read_only,trade"}))
        self.assertIn("提现", main._okx_perm_problem({"perm": "read_only,trade,withdraw"}))
        self.assertIn("无法确认", main._okx_perm_problem({}))
        self.assertIn("无法确认", main._okx_perm_problem({"perm": ""}))

    def test_live_switch_refuses_withdraw_key_and_accepts_trade_key(self):
        os.environ.update(OKX_API_KEY="k", OKX_API_SECRET="s", OKX_API_PASSPHRASE="p")
        cfg = lambda perm: {"code": "0", "data": [{"perm": perm, "posMode": "net_mode"}]}
        with mock.patch.object(main, "_okx_call", return_value=cfg("read_only,trade,withdraw")):
            res = main.live_switch({"enabled": True}, "tok")
        self.assertEqual(res.status_code, 400)
        self.assertIn("提现", json.loads(res.body)["reason"])
        self.assertFalse(main._LIVE_ENABLED)
        with mock.patch.object(main, "_okx_call", return_value=cfg("read_only,trade")):
            res = main.live_switch({"enabled": True}, "tok")
        self.assertTrue(res["ok"])
        self.assertTrue(main._LIVE_ENABLED)
        with mock.patch.object(main, "_okx_call", side_effect=AssertionError("关闭实盘不需要调 OKX")):
            self.assertTrue(main.live_switch({"enabled": False}, "tok")["ok"])  # 关闭永远可以

    def test_execute_live_order_refuses_withdraw_key(self):
        os.environ.update(OKX_API_KEY="k", OKX_API_SECRET="s", OKX_API_PASSPHRASE="p", DRY_RUN="false")
        main._LIVE_ENABLED = True
        sent = []

        def fake(method, path, params=None, body=None):
            sent.append(path)
            if path == "/api/v5/account/config":
                return {"code": "0", "data": [{"perm": "read_only,trade,withdraw", "posMode": "net_mode"}]}
            return {"code": "0", "data": []}
        rules = {"instId": "AAA-USDT-SWAP", "ctVal": 1.0, "ctValCcy": "AAA", "baseCcy": "AAA",
                 "lotSz": 0.01, "minSz": 0.01, "tickSz": 0.0001, "ctMult": 1.0}
        with mock.patch.object(main, "_okx_call", side_effect=fake), \
                mock.patch.object(market_router, "instrument_size_rules", return_value=rules):
            res = main.execute_live_order({"symbol": "AAAUSDT", "instId": "AAA-USDT-SWAP", "side": "LONG"}, "s1")
        self.assertFalse(res["executed"])
        self.assertIn("提现", res["reason"])
        self.assertNotIn("/api/v5/trade/order", sent)

    def test_dry_run_defaults_to_true_when_unset(self):
        os.environ.update(OKX_API_KEY="k", OKX_API_SECRET="s", OKX_API_PASSPHRASE="p")
        main._LIVE_ENABLED = True
        st = main._live_trading_status()
        self.assertFalse(st["live_trading"])
        self.assertIn("DRY_RUN", st["reason"])
        os.environ["DRY_RUN"] = "false"
        self.assertTrue(main._live_trading_status()["live_trading"])

    def test_health_and_version(self):
        h = main.health()
        self.assertEqual(h["version"], "2.0.0-p16")
        self.assertEqual(h["strategy_lab"]["name"], "v2.0-phase5")
        self.assertFalse(h["entries_halted"])
        self.assertEqual(main.app.version, main.VERSION)


if __name__ == "__main__":
    unittest.main()
