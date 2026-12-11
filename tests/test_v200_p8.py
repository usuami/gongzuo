"""v2.0.0-p8：读接口快照缓存 + /paper 瘦身（全部离线）。

只让“看”的变快，不改任何交易行为：
- GET /signals、GET /paper 60 秒内返回快照（cached=true），过期现场重算；
  快照超过 180 秒绝不返回（TTL 60 秒 < 180 秒，过期必重算）。
- /paper 瘦身：preview 只留看板用的 4 个键，signals 去掉 payload，
  超过 1KB 的 event 明细只留摘要；顶层字段不变，看板显示一致。
- GET /health 同款快照缓存（TTL 60 秒、最长只信 90 秒），
  贵的操作是对 Supabase 的 SELECT 1；持仓分隔线移到 header 上边
  （poshead 顶线 / posfirst 去底线），“当前持仓”三行成一个整体。
"""
import json, os, sys, tempfile, time, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
import main
import backtest_v2 as bt

SIGNALS_TOP_KEYS = {
    "generated_at_utc", "ai_capital_usdt", "ai_risk_budget_usdt",
    "btc_cooperates", "trend", "counts", "telegram", "webhook",
    "unified", "eligible_to_open", "blocked", "sources_ok", "skipped",
    "errors", "live_trading", "paper_only", "rules", "elapsed_seconds",
    "cached", "cache_age_seconds",
}
PAPER_TOP_KEYS = {
    "exists", "mode", "db_path", "has_position", "open_positions",
    "closed_positions", "signals", "events", "realized_pnl_usdt",
    "unrealized_pnl_usdt", "equity_usdt", "ai_capital_usdt",
    "db_persistent", "cached", "cache_age_seconds",
    # v2.0.0-p14：逐仓保证金字段（看板 AI 资金面板读它们）
    "used_margin_usdt", "free_margin_usdt", "margin_used_pct",
}
DASHBOARD_PREVIEW_KEYS = {"notional_usdt", "leverage", "tp1_quantity", "tp2_quantity"}


def fake_trend():
    return {
        "ok": True, "btc_cooperates": True, "error": None,
        "btc": {"symbol": "BTCUSDT", "aligned": True, "direction": "LONG",
                "h1": {"last": 47000.0}, "h4": {"last": 47000.0}},
        "eth": {"symbol": "ETHUSDT", "aligned": True, "direction": "SHORT",
                "h1": {"last": 1400.0}, "h4": {"last": 1400.0}},
        "sol": {}, "xrp": {}, "doge": {}, "endpoint_used": {},
    }


def fake_telegram():
    return {
        "ok": True, "channel": "binanceai888", "error": None,
        "counts": {"posts_parsed": 0, "symbols": 0, "watch": 0,
                   "distribution_short": 0, "short_invalid_watch": 0,
                   "cycle_continuation": 0, "unknown": 0},
        "candidates": [], "blocked": [], "by_symbol": {},
    }


def reset_caches():
    main._SIGNALS_CACHE.update(at=0.0, data=None)
    main._PAPER_CACHE.update(at=0.0, data=None)
    main._HEALTH_CACHE.update(at=0.0, data=None)


def rules_for(symbol):
    base = symbol[:-4]
    return {"instId": f"{base}-USDT-SWAP", "ctVal": 0.1, "ctValCcy": base,
            "baseCcy": base, "lotSz": 1.0, "minSz": 1.0, "tickSz": 0.01, "ctMult": 1.0}


def real_preview(symbol, score):
    state = {"equity": 10.0, "capital": 10.0, "drawdown_pct": 0.0, "losing_streak": 0,
             "day_pnl": 0.0, "open_risk": 0.0, "open_risk_long": 0.0,
             "open_risk_short": 0.0, "open_notional": 0.0, "open_count": 0}
    with mock.patch.object(main.market_router, "instrument_size_rules",
                          side_effect=rules_for), \
         mock.patch.object(main, "_risk_state", return_value=dict(state)):
        pv = main._risk_v2_preview(symbol, "LONG", 100.0, None,
                                   {"score": score, "indicators": {"atr": 0.5}})
    assert pv["ok"], pv
    return pv


def dashboard_ledger_values(snap):
    """按 dashboard.html 第 66 行的读取方式抽值：看板显示只取决于这些值。"""
    vals = [snap.get("exists"), snap.get("equity_usdt"),
            snap.get("realized_pnl_usdt"), snap.get("unrealized_pnl_usdt"),
            len(snap.get("open_positions") or [])]
    for x in snap.get("open_positions") or []:
        pv = x.get("preview") or {}
        notional = pv.get("notional_usdt")
        if notional is None and x.get("remaining_qty") is not None and x.get("entry") is not None:
            notional = x["remaining_qty"] * x["entry"]
        vals += [x.get("symbol"), x.get("side"), x.get("remaining_qty"),
                 x.get("entry"), x.get("last_price"), notional,
                 pv.get("leverage"), x.get("stop"), x.get("tp1"),
                 pv.get("tp1_quantity"), x.get("tp2"), pv.get("tp2_quantity"),
                 x.get("tp1_done")]
    for x in (snap.get("closed_positions") or [])[:3]:
        vals += [x.get("symbol"), x.get("side"),
                 float(x.get("realized_pnl") or 0) - float(x.get("fees_paid") or 0)]
    return vals


def full_snapshot_old_logic():
    """瘦身前的 _paper_snapshot 逻辑（行内复刻），用来对照看板取值。"""
    with main._paper_connect() as conn:
        open_rows = conn.execute("SELECT * FROM paper_positions WHERE status='OPEN' ORDER BY id DESC").fetchall()
        closed = conn.execute("SELECT * FROM paper_positions WHERE status='CLOSED' ORDER BY id DESC LIMIT 50").fetchall()
        all_positions = conn.execute("SELECT realized_pnl,fees_paid FROM paper_positions").fetchall()
        signal_rows = conn.execute("SELECT * FROM paper_signals ORDER BY created_at DESC LIMIT 50").fetchall()
        events = conn.execute("SELECT * FROM paper_events ORDER BY id DESC LIMIT 100").fetchall()

    def rowdict(r):
        d = dict(r)
        d["preview"] = json.loads(d.pop("preview_json")) if "preview_json" in d else None
        return d

    realized = sum(float(r["realized_pnl"]) - float(r["fees_paid"]) for r in all_positions)
    unrealized = 0.0
    for r in open_rows:
        mark = float(r["last_price"] or r["entry"])
        sign = 1.0 if r["side"] == "LONG" else -1.0
        unrealized += (mark - float(r["entry"])) * float(r["remaining_qty"]) * sign
    return {"exists": True, "mode": "paper", "db_path": main.PAPER_DB_PATH,
            "has_position": bool(open_rows),
            "open_positions": [rowdict(r) for r in open_rows],
            "closed_positions": [rowdict(r) for r in closed],
            "signals": [{**dict(r), "payload": json.loads(r["payload_json"])} for r in signal_rows],
            "events": [{**dict(r), "detail": json.loads(r["detail_json"])} for r in events],
            "realized_pnl_usdt": round(realized, 8),
            "unrealized_pnl_usdt": round(unrealized, 8),
            "equity_usdt": round(main._AI_CAPITAL_USDT + realized + unrealized, 8),
            "ai_capital_usdt": main._AI_CAPITAL_USDT}


class SignalsCacheTests(unittest.TestCase):
    def setUp(self):
        reset_caches()

    def tearDown(self):
        reset_caches()

    def _calls(self):
        trend = mock.Mock(side_effect=lambda *a, **k: fake_trend())
        tg = mock.Mock(side_effect=lambda *a, **k: fake_telegram())
        return trend, tg

    def test_first_call_computes_and_marks_not_cached(self):
        trend, tg = self._calls()
        with mock.patch.object(main, "fetch_trend", trend), \
             mock.patch.object(main, "fetch_telegram", tg):
            resp = main.signals()
        self.assertFalse(resp["cached"])
        self.assertEqual(resp["cache_age_seconds"], 0.0)
        self.assertEqual(set(resp.keys()), SIGNALS_TOP_KEYS)
        self.assertTrue(resp["btc_cooperates"])
        self.assertEqual(len(resp["eligible_to_open"]), 2)
        self.assertEqual(trend.call_count, 1)
        self.assertEqual(tg.call_count, 1)

    def test_second_call_within_ttl_serves_cache(self):
        trend, tg = self._calls()
        with mock.patch.object(main, "fetch_trend", trend), \
             mock.patch.object(main, "fetch_telegram", tg):
            first = main.signals()
            second = main.signals()
        self.assertTrue(second["cached"])
        self.assertGreaterEqual(second["cache_age_seconds"], 0.0)
        self.assertLess(second["cache_age_seconds"], 60.0)
        self.assertEqual(trend.call_count, 1)
        self.assertEqual(tg.call_count, 1)
        self.assertEqual(set(second.keys()), set(first.keys()))
        for k in ("trend", "unified", "eligible_to_open", "blocked",
                  "btc_cooperates", "counts", "telegram", "sources_ok"):
            self.assertEqual(second[k], first[k], k)

    def test_cache_older_than_180s_recomputes(self):
        trend, tg = self._calls()
        with mock.patch.object(main, "fetch_trend", trend), \
             mock.patch.object(main, "fetch_telegram", tg):
            main.signals()
            main._SIGNALS_CACHE["at"] = time.time() - 200
            resp = main.signals()
        self.assertFalse(resp["cached"])
        self.assertEqual(trend.call_count, 2)
        self.assertEqual(tg.call_count, 2)

    def test_cache_between_ttl_and_max_stale_also_recomputes(self):
        trend, tg = self._calls()
        with mock.patch.object(main, "fetch_trend", trend), \
             mock.patch.object(main, "fetch_telegram", tg):
            main.signals()
            main._SIGNALS_CACHE["at"] = time.time() - 100
            resp = main.signals()
        self.assertFalse(resp["cached"])
        self.assertEqual(trend.call_count, 2)

    def test_cached_response_refreshes_webhook_candidates(self):
        trend, tg = self._calls()
        saved = list(main._WEBHOOK_CANDIDATES)
        try:
            with mock.patch.object(main, "fetch_trend", trend), \
                 mock.patch.object(main, "fetch_telegram", tg):
                main.signals()
                main._WEBHOOK_CANDIDATES.append(
                    {"signal_id": "new-1", "symbol": "ETHUSDT", "direction": "LONG"})
                resp = main.signals()
            self.assertTrue(resp["cached"])
            self.assertEqual(resp["webhook"]["count"], len(saved) + 1)
            self.assertIn("new-1", [c["signal_id"] for c in resp["webhook"]["candidates"]])
        finally:
            main._WEBHOOK_CANDIDATES[:] = saved


class PaperSlimTests(unittest.TestCase):
    def setUp(self):
        reset_caches()
        self._tmp = tempfile.TemporaryDirectory()
        self._db_patch = mock.patch.object(
            main, "PAPER_DB_PATH", os.path.join(self._tmp.name, "x.db"))
        self._cap_patch = mock.patch.object(main, "_AI_CAPITAL_USDT", 10.0)
        self._db_patch.start()
        self._cap_patch.start()
        main._paper_init()

    def tearDown(self):
        self._cap_patch.stop()
        self._db_patch.stop()
        self._tmp.cleanup()
        reset_caches()

    def _seed_small(self):
        # 两个未平仓直接写库（不走开仓口子：real_preview 是 20x 满额仓，
        # v2.0.0-p14 起保证金门会拦；这里测的是 /paper 瘦身不是开仓）。
        with main._paper_connect() as conn:
            for i in range(2):
                pv = real_preview(f"S{i}USDT", 85)
                conn.execute("""INSERT INTO paper_positions(signal_id,symbol,side,entry,stop,tp1,tp2,
                    quantity,remaining_qty,tp1_done,status,realized_pnl,fees_paid,opened_at,
                    closed_at,last_price,preview_json) VALUES(?,?,?,?,?,?,?,?,?,0,'OPEN',
                    0,0,datetime('now'),NULL,?,?)""",
                    (f"open-{i}", f"S{i}USDT", "LONG", pv["entry"], pv["stop"], pv["tp1"], pv["tp2"],
                     pv["quantity"], pv["quantity"], pv["entry"], json.dumps(pv, ensure_ascii=False)))
                # 开仓口子本来会给每单记一条 paper_signals（opened），这里补上，
                # 否则 signals 只有后面手工插的 1 条，数量断言会挂。
                conn.execute("INSERT INTO paper_signals VALUES(?,?,?,?,?,?,datetime('now'))",
                             (f"open-{i}", f"S{i}USDT", "LONG",
                              json.dumps({"signal_id": f"open-{i}", "symbol": f"S{i}USDT",
                                          "direction": "LONG", "price": 100.0}, ensure_ascii=False),
                              "opened", None))
            pv = real_preview("C0USDT", 70)
        with main._paper_connect() as conn:
            conn.execute("""INSERT INTO paper_positions(signal_id,symbol,side,entry,stop,tp1,tp2,
                quantity,remaining_qty,tp1_done,status,realized_pnl,fees_paid,opened_at,
                closed_at,last_price,preview_json) VALUES(?,?,?,?,?,?,?,?,?,1,'CLOSED',
                ?,?,datetime('now'),datetime('now'),?,?)""",
                ("closed-0", "C0USDT", "LONG", 100.0, 99.0, 101.0, 102.0,
                 1.0, 0.0, 0.05, 0.001, 100.5, json.dumps(pv, ensure_ascii=False)))
            conn.execute("INSERT INTO paper_signals VALUES(?,?,?,?,?,?,datetime('now'))",
                         ("sig-0", "S0USDT", "LONG",
                          json.dumps({"signal_id": "sig-0", "symbol": "S0USDT",
                                      "direction": "LONG", "price": 100.0}, ensure_ascii=False),
                          "opened", None))
            conn.execute("INSERT INTO paper_events(signal_id,event,detail_json,created_at) "
                         "VALUES(?,?,?,datetime('now'))",
                         ("sig-0", "OPENED",
                          json.dumps({"symbol": "S0USDT", "side": "LONG",
                                      "entry": 100.0, "quantity": 1.0}, ensure_ascii=False)))
            big = {"trades": list(range(200)), "report": "x" * 5000}
            conn.execute("INSERT INTO paper_events(signal_id,event,detail_json,created_at) "
                         "VALUES(?,?,?,datetime('now'))",
                         (None, "BACKTEST_REPORT", json.dumps(big, ensure_ascii=False)))
            conn.commit()

    def test_paper_keeps_all_dashboard_fields(self):
        self._seed_small()
        snap = main.paper()
        self.assertEqual(set(snap.keys()), PAPER_TOP_KEYS)
        self.assertTrue(snap["exists"])
        self.assertEqual(len(snap["open_positions"]), 2)
        for pos in snap["open_positions"]:
            for f in ("symbol", "side", "remaining_qty", "entry", "last_price",
                      "stop", "tp1", "tp2", "tp1_done"):
                self.assertIn(f, pos, f)
            self.assertEqual(set(pos["preview"].keys()), DASHBOARD_PREVIEW_KEYS)
            self.assertGreater(pos["preview"]["notional_usdt"], 0)
            self.assertIn(pos["preview"]["leverage"], (10, 20, 30, 50))  # p22 分档
        self.assertEqual(len(snap["closed_positions"]), 1)
        self.assertEqual(set(snap["closed_positions"][0]["preview"].keys()),
                         DASHBOARD_PREVIEW_KEYS)

    def test_paper_dashboard_render_identical_to_full_snapshot(self):
        self._seed_small()
        slim = main.paper()
        full = full_snapshot_old_logic()
        self.assertEqual(dashboard_ledger_values(slim), dashboard_ledger_values(full))

    def test_paper_signals_drop_payload_and_big_event_detail_truncated(self):
        self._seed_small()
        snap = main.paper()
        # 种子：2 个开仓各写 1 条 + 手动插 1 条 = 3 条
        self.assertEqual(len(snap["signals"]), 3)
        for s in snap["signals"]:
            self.assertNotIn("payload", s)
            self.assertNotIn("payload_json", s)
        by_event = {e["event"]: e for e in snap["events"]}
        self.assertEqual(by_event["OPENED"]["detail"]["symbol"], "S0USDT")
        big = by_event["BACKTEST_REPORT"]["detail"]
        self.assertTrue(big["truncated"])
        self.assertGreater(big["detail_bytes"], 1024)

    def test_paper_cache_serves_and_stale_never_returned(self):
        self._seed_small()
        first = main.paper()
        self.assertFalse(first["cached"])
        with mock.patch.object(main, "_paper_snapshot",
                              side_effect=RuntimeError("DB 炸了")):
            second = main.paper()
        self.assertTrue(second["cached"])
        self.assertEqual(second["equity_usdt"], first["equity_usdt"])
        with mock.patch.object(main, "_paper_snapshot",
                              side_effect=RuntimeError("DB 炸了")):
            main._PAPER_CACHE["at"] = time.time() - 200
            third = main.paper()
        self.assertFalse(third.get("exists", True))
        self.assertIn("error", third)

    def test_paper_size_much_smaller_than_162k(self):
        # 贴近线上体量：15 未平仓 + 50 已平仓 + 50 signals + 100 events
        #（含 2 个真实回测报告大事件）。未平仓直接写库（不走开仓口子，
        # v2.0.0-p13 起开仓口子最多 6 个仓，这里测的是 /paper 瘦身不是开仓）。
        with main._paper_connect() as conn:
            for i in range(15):
                pv = real_preview(f"S{i}USDT", 85 if i % 3 == 0 else 75)
                conn.execute("""INSERT INTO paper_positions(signal_id,symbol,side,entry,stop,tp1,tp2,
                    quantity,remaining_qty,tp1_done,status,realized_pnl,fees_paid,opened_at,
                    closed_at,last_price,preview_json) VALUES(?,?,?,?,?,?,?,?,?,0,'OPEN',
                    0,0,datetime('now'),NULL,?,?)""",
                    (f"open-{i}", f"S{i}USDT", "LONG", 100.0, 99.0, 101.0, 102.0,
                     1.0, 1.0, 100.5, json.dumps(pv, ensure_ascii=False)))
            conn.commit()
        with main._paper_connect() as conn:
            for i in range(50):
                pv = real_preview(f"D{i}USDT", 70)
                conn.execute("""INSERT INTO paper_positions(signal_id,symbol,side,entry,stop,tp1,tp2,
                    quantity,remaining_qty,tp1_done,status,realized_pnl,fees_paid,opened_at,
                    closed_at,last_price,preview_json) VALUES(?,?,?,?,?,?,?,?,?,1,'CLOSED',
                    ?,?,datetime('now'),datetime('now'),?,?)""",
                    (f"closed-{i}", f"D{i}USDT", "LONG", 100.0, 99.0, 101.0, 102.0,
                     1.0, 0.0, 0.05, 0.001, 100.5, json.dumps(pv, ensure_ascii=False)))
            for i in range(50):
                conn.execute("INSERT INTO paper_signals VALUES(?,?,?,?,?,?,datetime('now'))",
                             (f"sig-{i}", f"E{i}USDT", "LONG",
                              json.dumps({"signal_id": f"sig-{i}", "symbol": f"E{i}USDT",
                                          "direction": "LONG", "price": 100.0,
                                          "timestamp": "2026-12-08T00:00:00Z"},
                                         ensure_ascii=False), "opened", None))
            for i in range(98):
                conn.execute("INSERT INTO paper_events(signal_id,event,detail_json,created_at) "
                             "VALUES(?,?,?,datetime('now'))",
                             (f"sig-{i}", "OPENED",
                              json.dumps({"symbol": f"E{i}USDT", "side": "LONG",
                                          "entry": 100.0, "quantity": 1.0}, ensure_ascii=False)))
            t0 = 1_700_000_000_000
            for _ in range(2):
                data = {}
                for s in [f"F{k}USDT" for k in range(6)]:
                    bars = [{"time": t0 + i * 3_600_000, "open": 100.0, "high": 101.0,
                             "low": 99.0, "close": 100.0 + (i % 5) * 0.2} for i in range(200)]
                    data[s] = {"h1": bars, "h4": bars, "funding": [], "rules": None, "trade": True}
                signals = {t0 + 3_600_000: [{"symbol": s, "direction": "LONG", "score": 85.0,
                                              "atr": 0.5} for s in data]}
                rep = bt.simulate(data, signals, t0, t0 + 200 * 3_600_000, 10.0, 60.0)
                conn.execute("INSERT INTO paper_events(signal_id,event,detail_json,created_at) "
                             "VALUES(?,?,?,datetime('now'))",
                             (None, "BACKTEST_REPORT", json.dumps(rep, ensure_ascii=False)))
            conn.commit()
        slim = main.paper()
        slim_bytes = len(json.dumps(slim, ensure_ascii=False).encode())
        full = full_snapshot_old_logic()
        full_bytes = len(json.dumps(full, ensure_ascii=False).encode())
        self.assertLess(slim_bytes, 81000,
                        f"瘦身后仍 {slim_bytes} 字节，未达到 162KB 的一半")
        self.assertLess(slim_bytes, full_bytes * 0.6,
                        f"瘦身后 {slim_bytes} 字节，未比瘦身前 {full_bytes} 字节少 40%")
        self.assertEqual(dashboard_ledger_values(slim), dashboard_ledger_values(full))

    def test_version_is_2_0_0_p8(self):
        self.assertEqual(main.VERSION, "2.0.0-p32")
        self.assertEqual(main.health()["version"], "2.0.0-p32")


HEALTH_TOP_KEYS = {
    "ok", "version", "mode", "signal_engine", "risk_engine",
    "live_trading", "live", "paper_engine", "strategy_lab",
    "entries_halted", "paper_db_persistent", "paper_db_connected",
    "paper_db_backend", "paper_db_path", "checked_at",
    "cached", "cache_age_seconds",
    # v2.0.0-p12：实盘阶梯监控状态（/health 顶层新增字段）
    "live_ladder", "live_ladder_on",
}


class HealthCacheTests(unittest.TestCase):
    def setUp(self):
        reset_caches()

    def tearDown(self):
        reset_caches()

    def test_first_call_computes_and_marks_not_cached(self):
        db = mock.Mock(side_effect=lambda: True)
        with mock.patch.object(main, "_paper_db_connected", db):
            resp = main.health()
        self.assertFalse(resp["cached"])
        self.assertEqual(resp["cache_age_seconds"], 0.0)
        self.assertEqual(set(resp.keys()), HEALTH_TOP_KEYS)
        self.assertEqual(resp["version"], "2.0.0-p32")
        self.assertTrue(resp["paper_db_connected"])
        self.assertEqual(db.call_count, 1)

    def test_second_call_within_ttl_serves_cache_without_db_roundtrip(self):
        db = mock.Mock(side_effect=lambda: True)
        with mock.patch.object(main, "_paper_db_connected", db):
            first = main.health()
            second = main.health()
        self.assertTrue(second["cached"])
        self.assertGreaterEqual(second["cache_age_seconds"], 0.0)
        self.assertLess(second["cache_age_seconds"], 60.0)
        self.assertEqual(db.call_count, 1)
        self.assertEqual(set(second.keys()), set(first.keys()))
        for k in ("ok", "version", "mode", "live_trading", "live",
                  "paper_engine", "strategy_lab", "entries_halted",
                  "paper_db_connected", "paper_db_backend", "checked_at"):
            self.assertEqual(second[k], first[k], k)

    def test_cache_older_than_90s_recomputes(self):
        db = mock.Mock(side_effect=lambda: True)
        with mock.patch.object(main, "_paper_db_connected", db):
            main.health()
            main._HEALTH_CACHE["at"] = time.time() - 100
            resp = main.health()
        self.assertFalse(resp["cached"])
        self.assertEqual(db.call_count, 2)

    def test_health_route_points_at_cached_wrapper(self):
        # p8 的教训：装饰器搬家后路由可能仍指向现场算的函数；直接断言
        # GET /health 唯一路由的 endpoint 就是带缓存的 health()。
        routes = [r for r in main.app.routes
                  if getattr(r, "path", None) == "/health"
                  and "GET" in getattr(r, "methods", set())]
        self.assertEqual(len(routes), 1)
        self.assertIs(routes[0].endpoint, main.health)
        self.assertIsNot(routes[0].endpoint, main._compute_health)


class DashboardDividerTests(unittest.TestCase):
    def _html(self):
        return main.dashboard_page().body.decode("utf-8")

    def test_position_divider_is_above_each_header(self):
        html = self._html()
        # CSS：poshead 顶线且无底线；posfirst 只去底线（顶线由“持仓数量”行提供）
        self.assertIn(".riskline.poshead{border-top:1px solid #1d2725;border-bottom:0}", html)
        self.assertIn(".riskline.posfirst{border-bottom:0}", html)
        # 模板：旧写法（裸 riskline 紧贴“当前持仓”，线画在 header 和现价之间）已消失
        self.assertNotIn('<div class="riskline"><span>当前持仓 ', html)
        # 顺序断言：分隔线标记（poshead/posfirst）在 positions 模板里出现在
        # “当前持仓”之前，即线在 header 上边，不在 header 和现价之间
        seg = html[html.index("$('paperState')"):]
        head = seg.index("当前持仓")
        self.assertIn("poshead", seg[:head])
        self.assertIn("posfirst", seg[:head])
        # “当前模拟持仓数量”行保留底线：它就是第一个持仓上边的那条线
        self.assertIn('<div class="riskline"><span>当前模拟持仓数量</span>', html)


if __name__ == "__main__":
    unittest.main()
