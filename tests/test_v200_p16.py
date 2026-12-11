"""v2.0.0-p16：看板“实盘持仓”面板（全部离线，不碰真 OKX）。

看板之前只有“模拟盘账本”面板（内部纸面账本）。切到模拟盘/实盘后，
工作台信号下的是 OKX 里的真单（模拟盘环境或实盘环境），只记在数据库
live_positions 表里，看板上没有任何地方显示。p16 新增只读接口
GET /live/positions：数据库 live_positions OPEN 行 + OKX 持仓对账，
看板新增“实盘持仓”面板显示。只读，不下单、不改仓、不撤单。
见 LOCAL-TEST-2.0.0-p16.md。
"""
import json, os, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
from test_v200_p1_webhook import main

LIVE = {"OKX_API_KEY": "live-k", "OKX_API_SECRET": "live-s",
        "OKX_API_PASSPHRASE": "live-p"}
DEMO = {"OKX_DEMO_API_KEY": "demo-k", "OKX_DEMO_API_SECRET": "demo-s",
        "OKX_DEMO_API_PASSPHRASE": "demo-p"}


def _okx_pos(inst, pos, side="net", avg_px="100", last="105", upl="5",
             lever="10", margin="10", liq="90", ctime="1730000000000"):
    return {"instId": inst, "pos": str(pos), "posSide": side, "avgPx": avg_px,
            "last": last, "upl": upl, "lever": lever, "margin": margin,
            "liqPx": liq, "cTime": ctime, "mgnMode": "isolated"}


class _TempDB(unittest.TestCase):
    def _ctx(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._patches = [
            mock.patch.object(main, "PAPER_DB_PATH", os.path.join(self._tmp.name, "x.db")),
            mock.patch.object(main, "_AI_CAPITAL_USDT", 10.0),
            mock.patch.object(main, "AI_SETTINGS_PATH", Path(self._tmp.name) / "settings.json"),
        ]
        for p in self._patches:
            p.start()
        main._TRADE_MODE = "paper"
        main._TRADE_MODE_PREV = None
        main._LIVE_ENABLED = False
        main._ENTRIES_HALTED = False
        main._LIVE_POSITIONS_CACHE.update(at=0.0, data=None, mode=None)
        main._paper_init()
        with main._paper_connect() as conn:
            conn.execute("DELETE FROM live_positions")
            conn.execute("DELETE FROM live_events")
            conn.commit()
        main._OPEN_LIVE_POSITIONS.clear()
        return self._tmp

    def tearDown(self):
        try:
            main._TRADE_MODE = "paper"
            main._TRADE_MODE_PREV = None
            main._LIVE_ENABLED = False
            main._ENTRIES_HALTED = False
            main._LIVE_POSITIONS_CACHE.update(at=0.0, data=None, mode=None)
            main._OPEN_LIVE_POSITIONS.clear()
        except Exception:
            pass
        for p in reversed(getattr(self, "_patches", [])):
            p.stop()
        tmp = getattr(self, "_tmp", None)
        if tmp is not None:
            tmp.cleanup()

    def _seed_live(self, sid="lv-1", symbol="BTCUSDT", inst="BTC-USDT-SWAP", side="LONG",
                   entry=100.0, stop=98.0, tp1=102.0, tp2=104.0, qty=1.0,
                   algos=("a1", "a2"), atr=1.0, r=2.0):
        with main._paper_connect() as conn:
            main._live_record_open(conn, sid, symbol, inst, side, entry, stop, tp1, tp2,
                                   qty, list(algos), atr, r)
            conn.commit()

    def _db_row(self, sid="lv-1"):
        with main._paper_connect() as conn:
            row = conn.execute("SELECT * FROM live_positions WHERE signal_id=?", (sid,)).fetchone()
            return dict(row) if row else None


class MergeTests(_TempDB):
    def test_matched_db_row_gets_db_stops_and_okx_price(self):
        self._ctx()
        self._seed_live()
        with mock.patch.dict(os.environ, {**LIVE}), \
                mock.patch.object(main, "_okx_call", return_value={
                    "code": "0", "data": [_okx_pos("BTC-USDT-SWAP", 1)], "msg": ""}):
            res = main.live_positions()
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["positions"]), 1)
        x = res["positions"][0]
        self.assertEqual(x["symbol"], "BTCUSDT")
        self.assertEqual(x["side"], "LONG")
        self.assertEqual(x["entry"], 100.0)
        self.assertEqual(x["stop"], 98.0)
        self.assertEqual(x["tp1"], 102.0)
        self.assertEqual(x["tp2"], 104.0)
        self.assertEqual(x["last_price"], 105.0)
        self.assertEqual(x["unrealized_pnl_usdt"], 5.0)
        self.assertEqual(x["leverage"], 10.0)
        self.assertEqual(x["margin_usdt"], 10.0)
        self.assertEqual(x["liq_price"], 90.0)
        self.assertFalse(x["unknown"])
        self.assertFalse(x["stale"])
        self.assertEqual(res["unknown_count"], 0)
        self.assertEqual(res["stale_count"], 0)
        self.assertFalse(res["okx_unavailable"])

    def test_net_mode_negative_pos_is_short(self):
        self._ctx()
        self._seed_live(sid="lv-s", symbol="ETHUSDT", inst="ETH-USDT-SWAP", side="SHORT",
                        entry=3000.0, stop=3100.0, tp1=2900.0, tp2=2800.0, qty=2.0)
        with mock.patch.dict(os.environ, {**LIVE}), \
                mock.patch.object(main, "_okx_call", return_value={
                    "code": "0",
                    "data": [_okx_pos("ETH-USDT-SWAP", -2, avg_px="3000", last="2950",
                                      upl="100", lever="5", margin="1200", liq="4000")],
                    "msg": ""}):
            res = main.live_positions()
        self.assertEqual(len(res["positions"]), 1)
        x = res["positions"][0]
        self.assertEqual(x["side"], "SHORT")
        self.assertEqual(x["entry"], 3000.0)
        self.assertEqual(x["stop"], 3100.0)
        self.assertEqual(x["last_price"], 2950.0)
        self.assertEqual(x["unrealized_pnl_usdt"], 100.0)
        self.assertFalse(x["unknown"])
        self.assertFalse(x["stale"])

    def test_okx_only_position_is_unknown(self):
        self._ctx()
        with mock.patch.dict(os.environ, {**LIVE}), \
                mock.patch.object(main, "_okx_call", return_value={
                    "code": "0",
                    "data": [_okx_pos("ETH-USDT-SWAP", 2, avg_px="3000", last="3050",
                                      upl="100", lever="5", margin="1200", liq="2000")],
                    "msg": ""}):
            res = main.live_positions()
        self.assertEqual(len(res["positions"]), 1)
        x = res["positions"][0]
        self.assertTrue(x["unknown"])
        self.assertFalse(x["stale"])
        self.assertEqual(x["symbol"], "ETHUSDT")
        self.assertEqual(x["side"], "LONG")
        self.assertEqual(x["entry"], 3000.0)
        self.assertEqual(x["last_price"], 3050.0)
        self.assertEqual(x["unrealized_pnl_usdt"], 100.0)
        self.assertIsNone(x["stop"])
        self.assertIsNone(x["tp1"])
        self.assertEqual(res["unknown_count"], 1)

    def test_db_row_missing_on_okx_is_stale_and_kept(self):
        self._ctx()
        self._seed_live()
        with mock.patch.dict(os.environ, {**LIVE}), \
                mock.patch.object(main, "_okx_call",
                                  return_value={"code": "0", "data": [], "msg": ""}):
            res = main.live_positions()
        self.assertEqual(len(res["positions"]), 1)
        x = res["positions"][0]
        self.assertTrue(x["stale"])
        self.assertFalse(x["unknown"])
        self.assertEqual(x["entry"], 100.0)
        self.assertEqual(x["stop"], 98.0)
        self.assertEqual(res["stale_count"], 1)
        row = self._db_row("lv-1")
        self.assertIsNotNone(row)  # 不删数据库行
        self.assertEqual(row["status"], "OPEN")

    def test_okx_failure_returns_db_rows_without_500(self):
        self._ctx()
        self._seed_live()
        with mock.patch.dict(os.environ, {**LIVE}), \
                mock.patch.object(main, "_okx_call",
                                  return_value={"code": "50001", "msg": "x", "data": []}):
            res = main.live_positions()
        self.assertTrue(res["ok"])  # 不抛 500
        self.assertTrue(res["okx_unavailable"])
        self.assertIn("reason", res)
        self.assertEqual(len(res["positions"]), 1)
        x = res["positions"][0]
        self.assertEqual(x["entry"], 100.0)
        self.assertFalse(x["stale"])  # OKX 读失败不能断定仓已平
        self.assertIsNone(x["unrealized_pnl_usdt"])

    def test_okx_exception_returns_db_rows_without_500(self):
        self._ctx()
        self._seed_live()
        with mock.patch.dict(os.environ, {**LIVE}), \
                mock.patch.object(main, "_okx_call", side_effect=RuntimeError("boom")):
            res = main.live_positions()
        self.assertTrue(res["ok"])
        self.assertTrue(res["okx_unavailable"])
        self.assertEqual(len(res["positions"]), 1)

    def test_empty_positions(self):
        self._ctx()
        with mock.patch.dict(os.environ, {**LIVE}), \
                mock.patch.object(main, "_okx_call",
                                  return_value={"code": "0", "data": [], "msg": ""}):
            res = main.live_positions()
        self.assertTrue(res["ok"])
        self.assertEqual(res["positions"], [])
        self.assertEqual(res["unknown_count"], 0)
        self.assertEqual(res["stale_count"], 0)
        self.assertFalse(res["okx_unavailable"])


class ModeReadingTests(_TempDB):
    def test_demo_mode_reads_demo_account(self):
        self._ctx()
        main._TRADE_MODE = "demo"
        main._LIVE_ENABLED = True
        with mock.patch.dict(os.environ, {**LIVE, **DEMO}), \
                mock.patch.object(main, "_okx_call",
                                  return_value={"code": "0", "data": [], "msg": ""}):
            self.assertEqual(main._okx_creds(), ("demo-k", "demo-s", "demo-p"))
            res = main.live_positions()
        self.assertEqual(res["reading_account"], "demo")
        self.assertEqual(res["okx_key_set"], "demo")
        self.assertEqual(res["trade_mode"], "demo")

    def test_live_mode_reads_live_account(self):
        self._ctx()
        main._TRADE_MODE = "live"
        main._LIVE_ENABLED = True
        with mock.patch.dict(os.environ, {**LIVE, **DEMO}), \
                mock.patch.object(main, "_okx_call",
                                  return_value={"code": "0", "data": [], "msg": ""}):
            self.assertEqual(main._okx_creds(), ("live-k", "live-s", "live-p"))
            res = main.live_positions()
        self.assertEqual(res["reading_account"], "live")
        self.assertEqual(res["okx_key_set"], "live")

    def test_paper_mode_reads_live_account(self):
        self._ctx()
        with mock.patch.dict(os.environ, {**LIVE}), \
                mock.patch.object(main, "_okx_call",
                                  return_value={"code": "0", "data": [], "msg": ""}):
            self.assertEqual(main._okx_creds(), ("live-k", "live-s", "live-p"))
            res = main.live_positions()
        self.assertEqual(res["reading_account"], "live")
        self.assertEqual(res["trade_mode"], "paper")


class CacheTests(_TempDB):
    def test_second_call_within_30s_uses_cache(self):
        self._ctx()
        okx = mock.Mock(return_value={"code": "0", "data": [], "msg": ""})
        with mock.patch.dict(os.environ, {**LIVE}), \
                mock.patch.object(main, "_okx_call", okx):
            r1 = main.live_positions()
            r2 = main.live_positions()
        self.assertFalse(r1["cached"])
        self.assertTrue(r2["cached"])
        self.assertEqual(okx.call_count, 1)

    def test_failure_is_not_cached(self):
        self._ctx()
        okx = mock.Mock(return_value={"code": "50001", "msg": "x", "data": []})
        with mock.patch.dict(os.environ, {**LIVE}), \
                mock.patch.object(main, "_okx_call", okx):
            r1 = main.live_positions()
            r2 = main.live_positions()
        self.assertTrue(r1["okx_unavailable"])
        self.assertFalse(r2["cached"])
        self.assertEqual(okx.call_count, 2)


class DashboardTests(_TempDB):
    def test_dashboard_has_live_positions_panel(self):
        html_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "dashboard.html")
        with open(html_path, encoding="utf-8") as f:
            html = f.read()
        self.assertIn("实盘持仓", html)
        self.assertIn("LIVE POSITIONS", html)
        self.assertIn("/live/positions", html)
        self.assertIn('id="livePositionsState"', html)
        self.assertIn("renderLivePositions", html)
        self.assertIn("非本服务开仓，阶梯保护不接管", html)
        self.assertIn("OKX 上无此持仓", html)

    def test_paper_count_is_six_not_five(self):
        html_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "dashboard.html")
        with open(html_path, encoding="utf-8") as f:
            html = f.read()
        self.assertIn("length} / 6", html)
        self.assertNotIn("length} / 5", html)

    def test_version_is_p16(self):
        self.assertEqual(main.VERSION, "2.0.0-p20")
        self.assertEqual(main.health()["version"], "2.0.0-p20")


if __name__ == "__main__":
    unittest.main()
