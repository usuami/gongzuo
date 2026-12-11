"""v2.0.0-p15：看板三档交易模式（全部离线，不碰真 OKX）。

p14 之前下单环境由 Render 变量 OKX_DEMO 决定（true=模拟盘，false=实盘），
看板开关只管下不下单。p15 起环境由交易模式 paper/demo/live 决定：
paper 只记纸面账本不下 OKX 单；demo 下单走 OKX 模拟盘环境 + 模拟盘密钥；
live 下单走真实 OKX + 实盘密钥。模式持久化（设置文件 + 数据库
__trade_mode__ 行），首次启动无记录时按旧开关 + OKX_DEMO 迁移，默认 paper。
见 LOCAL-TEST-2.0.0-p15.md。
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
CFG_OK = {"code": "0", "data": [{"perm": "read,trade"}]}


class FakeResp:
    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


class _TempDB(unittest.TestCase):
    def _ctx(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._patches = [
            mock.patch.object(main, "PAPER_DB_PATH", os.path.join(self._tmp.name, "x.db")),
            mock.patch.object(main, "_AI_CAPITAL_USDT", 10.0),
            mock.patch.object(main, "AI_SETTINGS_PATH", Path(self._tmp.name) / "settings.json"),
            mock.patch.object(main, "_admin_token", return_value="t"),
        ]
        for p in self._patches:
            p.start()
        # 全新状态：模式 paper，上次模式无，开关关，不 halt
        main._TRADE_MODE = "paper"
        main._TRADE_MODE_PREV = None
        main._LIVE_ENABLED = False
        main._ENTRIES_HALTED = False
        main._paper_init()
        return self._tmp

    def _cfg_ok(self):
        return mock.patch.object(main, "_okx_call", return_value=CFG_OK)

    def tearDown(self):
        # 模式和 halt 是进程共享的全局变量：每个用例结束都复位，免得后面的
        # 测试模块读到 demo/live 模式或 halt 状态。
        try:
            main._TRADE_MODE = "paper"
            main._TRADE_MODE_PREV = None
            main._LIVE_ENABLED = False
            main._ENTRIES_HALTED = False
        except Exception:
            pass
        for p in reversed(getattr(self, "_patches", [])):
            p.stop()
        tmp = getattr(self, "_tmp", None)
        if tmp is not None:
            tmp.cleanup()


class DefaultAndMigrationTests(_TempDB):
    def test_fresh_db_defaults_to_paper(self):
        self._ctx()
        main._load_trade_mode()
        self.assertEqual(main._TRADE_MODE, "paper")
        self.assertFalse(main._LIVE_ENABLED)
        st = main._live_trading_status()
        self.assertFalse(st["live_trading"])
        self.assertTrue(st["paper_only"])
        self.assertIn("纸面模式", st["reason"])
        self.assertEqual(st["trade_mode"], "paper")

    def test_migration_switch_on_and_demo_env_goes_demo(self):
        self._ctx()
        main._LIVE_ENABLED = True
        with mock.patch.dict(os.environ, {"OKX_DEMO": "true"}):
            main._load_trade_mode()
        self.assertEqual(main._TRADE_MODE, "demo")
        self.assertTrue(main._LIVE_ENABLED)

    def test_migration_switch_on_and_no_demo_env_goes_live(self):
        self._ctx()
        main._LIVE_ENABLED = True
        with mock.patch.dict(os.environ, {"OKX_DEMO": "false"}):
            main._load_trade_mode()
        self.assertEqual(main._TRADE_MODE, "live")
        self.assertTrue(main._LIVE_ENABLED)

    def test_migration_switch_off_goes_paper(self):
        self._ctx()
        main._LIVE_ENABLED = False
        with mock.patch.dict(os.environ, {"OKX_DEMO": "true"}):
            main._load_trade_mode()
        self.assertEqual(main._TRADE_MODE, "paper")
        self.assertFalse(main._LIVE_ENABLED)

    def test_persisted_mode_wins_over_migration(self):
        # 已存过 demo：即使之后环境变量像“开关开 + 实盘环境”，加载后仍是 demo。
        self._ctx()
        main._set_trade_mode("demo")
        main._TRADE_MODE = "paper"
        main._TRADE_MODE_PREV = None
        main._LIVE_ENABLED = False
        main._LIVE_ENABLED = True
        with mock.patch.dict(os.environ, {"OKX_DEMO": "false"}):
            main._load_trade_mode()
        self.assertEqual(main._TRADE_MODE, "demo")


class ModeEnvTests(_TempDB):
    def _seen_call(self, mode, env):
        seen = {}

        def fake_request(method, url, headers=None, data=None, timeout=None):
            seen.update(headers or {})
            return FakeResp({"code": "0", "data": []})

        main._set_trade_mode(mode)
        with mock.patch.dict(os.environ, env):
            with mock.patch.object(main.requests, "request", side_effect=fake_request):
                main._okx_call("GET", "/api/v5/account/balance", {"ccy": "USDT"})
        return seen

    def test_demo_mode_uses_demo_key_and_header_without_demo_env(self):
        self._ctx()
        seen = self._seen_call("demo", {**LIVE, **DEMO})  # OKX_DEMO 未设置
        self.assertEqual(seen["OK-ACCESS-KEY"], "demo-k")
        self.assertEqual(seen.get("x-simulated-trading"), "1")
        self.assertNotIn("live-k", json.dumps(seen))

    def test_live_mode_no_demo_header_even_with_demo_env_true(self):
        self._ctx()
        seen = self._seen_call("live", {**LIVE, **DEMO, "OKX_DEMO": "true"})
        self.assertEqual(seen["OK-ACCESS-KEY"], "live-k")
        self.assertNotIn("x-simulated-trading", seen)
        self.assertNotIn("demo-k", json.dumps(seen))

    def test_creds_for_never_falls_back(self):
        self._ctx()
        with mock.patch.dict(os.environ, {**LIVE}):
            self.assertEqual(main._okx_creds_for("demo"), ("", "", ""))
        with mock.patch.dict(os.environ, {**DEMO}):
            self.assertEqual(main._okx_creds_for("live"), ("", "", ""))

    def test_paper_mode_live_trading_false(self):
        self._ctx()
        main._set_trade_mode("paper")
        with mock.patch.dict(os.environ, {**LIVE, **DEMO, "DRY_RUN": "false"}):
            st = main._live_trading_status()
        self.assertFalse(st["live_trading"])
        self.assertTrue(st["paper_only"])
        self.assertEqual(st["trade_mode"], "paper")
        self.assertEqual(st["okx_key_set"], "live")  # paper 返回 live 作只读默认身份


class ModeEndpointTests(_TempDB):
    def test_set_mode_demo_persists_and_reloads(self):
        self._ctx()
        with mock.patch.dict(os.environ, {**DEMO}), self._cfg_ok():
            res = main.set_trade_mode({"mode": "demo"}, x_admin_token="t")
        self.assertTrue(res["ok"])
        self.assertEqual(res["trade_mode"], "demo")
        self.assertTrue(res["live_enabled"])
        self.assertEqual(res["status"]["trade_mode"], "demo")
        self.assertEqual(res["status"]["okx_key_set"], "demo")
        with main._paper_connect() as conn:
            row = conn.execute("SELECT status FROM strategy_state WHERE strategy='__trade_mode__'").fetchone()
            ev = conn.execute("SELECT event FROM paper_events WHERE event='TRADE_MODE_CHANGED'").fetchone()
        self.assertEqual(row["status"], "demo")
        self.assertIsNotNone(ev)
        # 模拟重启：全局变量清掉，再加载，模式还在
        main._TRADE_MODE = "paper"
        main._TRADE_MODE_PREV = None
        main._LIVE_ENABLED = False
        main._load_trade_mode()
        self.assertEqual(main._TRADE_MODE, "demo")

    def test_set_mode_demo_without_demo_keys_refused(self):
        self._ctx()
        with mock.patch.dict(os.environ, {**LIVE}), self._cfg_ok() as okx:
            res = main.set_trade_mode({"mode": "demo"}, x_admin_token="t")
        self.assertEqual(res.status_code, 400)
        self.assertIn("模拟盘密钥", json.loads(res.body.decode("utf-8"))["reason"])
        self.assertEqual(main._TRADE_MODE, "paper")
        okx.assert_not_called()  # 密钥不全时不该去读 OKX 配置
        # demo 模式下模拟盘密钥不全：creds 为空，绝不出现实盘密钥值
        main._set_trade_mode("demo")
        with mock.patch.dict(os.environ, {**LIVE}):
            self.assertEqual(main._okx_creds(), ("", "", ""))
            self.assertNotIn("live-k", json.dumps(main._okx_creds()))

    def test_set_mode_live_without_live_keys_refused(self):
        self._ctx()
        with mock.patch.dict(os.environ, {**DEMO}), self._cfg_ok():
            res = main.set_trade_mode({"mode": "live"}, x_admin_token="t")
        self.assertEqual(res.status_code, 400)
        self.assertIn("实盘密钥", json.loads(res.body.decode("utf-8"))["reason"])
        self.assertEqual(main._TRADE_MODE, "paper")
        with mock.patch.dict(os.environ, {**DEMO}):
            self.assertEqual(main._okx_creds_for("live"), ("", "", ""))

    def test_set_mode_live_with_withdraw_perm_refused(self):
        self._ctx()
        bad = {"code": "0", "data": [{"perm": "read,trade,withdraw"}]}
        with mock.patch.dict(os.environ, {**LIVE}), \
                mock.patch.object(main, "_okx_call", return_value=bad):
            res = main.set_trade_mode({"mode": "live"}, x_admin_token="t")
        self.assertEqual(res.status_code, 400)
        self.assertIn("提现", json.loads(res.body.decode("utf-8"))["reason"])
        self.assertEqual(main._TRADE_MODE, "paper")  # 检查失败恢复原模式

    def test_set_mode_live_config_error_restores_paper(self):
        self._ctx()
        with mock.patch.dict(os.environ, {**LIVE}), \
                mock.patch.object(main, "_okx_call",
                                  return_value={"code": "50001", "msg": "x", "data": []}):
            res = main.set_trade_mode({"mode": "live"}, x_admin_token="t")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(main._TRADE_MODE, "paper")

    def test_invalid_mode_400(self):
        self._ctx()
        res = main.set_trade_mode({"mode": "real"}, x_admin_token="t")
        self.assertEqual(res.status_code, 400)
        res2 = main.set_trade_mode({}, x_admin_token="t")
        self.assertEqual(res2.status_code, 400)

    def test_mode_endpoint_requires_admin_token(self):
        self._ctx()
        res = main.set_trade_mode({"mode": "demo"}, x_admin_token="wrong")
        self.assertEqual(res.status_code, 401)

    def test_switching_mode_does_not_clear_halt(self):
        self._ctx()
        main._set_halt(True)
        self.assertTrue(main._ENTRIES_HALTED)
        with mock.patch.dict(os.environ, {**DEMO}), self._cfg_ok():
            res = main.set_trade_mode({"mode": "demo"}, x_admin_token="t")
        self.assertTrue(res["ok"])
        self.assertTrue(main._ENTRIES_HALTED)
        main.set_trade_mode({"mode": "paper"}, x_admin_token="t")
        self.assertTrue(main._ENTRIES_HALTED)


class LiveSwitchCompatTests(_TempDB):
    def test_switch_off_goes_paper_and_remembers_demo(self):
        self._ctx()
        with mock.patch.dict(os.environ, {**DEMO}), self._cfg_ok():
            res = main.set_trade_mode({"mode": "demo"}, x_admin_token="t")
        self.assertTrue(res["ok"])
        self.assertEqual(main._TRADE_MODE_PREV, "demo")
        res2 = main.live_switch({"enabled": False}, x_admin_token="t")
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["trade_mode"], "paper")
        self.assertFalse(res2["live_enabled"])
        self.assertEqual(main._TRADE_MODE_PREV, "demo")

    def test_switch_on_restores_demo(self):
        self._ctx()
        with mock.patch.dict(os.environ, {**DEMO}), self._cfg_ok():
            main.set_trade_mode({"mode": "demo"}, x_admin_token="t")
            main.live_switch({"enabled": False}, x_admin_token="t")
            res = main.live_switch({"enabled": True}, x_admin_token="t")
        self.assertTrue(res["ok"])
        self.assertEqual(res["trade_mode"], "demo")
        self.assertTrue(res["live_enabled"])

    def test_switch_on_without_prev_prefers_demo_when_demo_keys_present(self):
        self._ctx()
        with mock.patch.dict(os.environ, {**LIVE, **DEMO}), self._cfg_ok():
            res = main.live_switch({"enabled": True}, x_admin_token="t")
        self.assertTrue(res["ok"])
        self.assertEqual(res["trade_mode"], "demo")

    def test_switch_on_without_prev_falls_back_to_live_when_no_demo_keys(self):
        self._ctx()
        with mock.patch.dict(os.environ, {**LIVE}), self._cfg_ok():
            res = main.live_switch({"enabled": True}, x_admin_token="t")
        self.assertTrue(res["ok"])
        self.assertEqual(res["trade_mode"], "live")

    def test_switch_on_without_any_keys_refused(self):
        self._ctx()
        empty = {k: "" for k in list(LIVE) + list(DEMO)}
        with mock.patch.dict(os.environ, empty), self._cfg_ok():
            res = main.live_switch({"enabled": True}, x_admin_token="t")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(main._TRADE_MODE, "paper")


class HealthAndVersionTests(_TempDB):
    def test_health_reports_trade_mode(self):
        self._ctx()
        with mock.patch.dict(os.environ, {**DEMO}), self._cfg_ok():
            main.set_trade_mode({"mode": "demo"}, x_admin_token="t")
        with main._HEALTH_CACHE_LOCK:
            main._HEALTH_CACHE.update(at=0.0, data=None)
        h = main.health()
        self.assertEqual(h["live"]["trade_mode"], "demo")
        self.assertTrue(h["live"]["okx_demo"])
        self.assertEqual(h["live"]["okx_key_set"], "demo")

    def test_version_is_p15(self):
        self._ctx()
        self.assertEqual(main.VERSION, "2.0.0-p24")
        self.assertEqual(main.health()["version"], "2.0.0-p24")


if __name__ == "__main__":
    unittest.main()
