"""v2.0.0-p12：模拟盘密钥与实盘密钥分开（全部离线，不碰真 OKX）。

模拟盘只用模拟盘密钥（OKX_DEMO_API_KEY/SECRET/PASSPHRASE），实盘只用
实盘密钥（OKX_API_KEY/SECRET/PASSPHRASE），两套密钥绝不混用、不回退：
模拟盘密钥没配齐时服务拒绝下单，绝不用实盘密钥代替。
_okx_call 发出的请求只带当前那套密钥的签名头，模拟盘模式另带
x-simulated-trading: 1。_live_trading_status 只报用哪套密钥，不报密钥值。
"""
import json, os, sys, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
import test_v200_p1_webhook as p1
from test_v200_p1_webhook import main

LIVE = {"OKX_API_KEY": "live-k", "OKX_API_SECRET": "live-s",
        "OKX_API_PASSPHRASE": "live-p"}
DEMO = {"OKX_DEMO_API_KEY": "demo-k", "OKX_DEMO_API_SECRET": "demo-s",
        "OKX_DEMO_API_PASSPHRASE": "demo-p"}


class FakeResp:
    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


class DemoKeyTests(unittest.TestCase):
    def setUp(self):
        p1.WebhookGateTests.setUp(self)

    def tearDown(self):
        # v2.0.0-p14：setUp 启动的 patch（含 MARGIN_BUFFER=1.0）必须停掉，
        # 否则泄漏到后面的测试（p14 的缓冲测试会读到 1.0 而不是 1.05）。
        p1.WebhookGateTests.tearDown(self)

    def test_version_is_p12(self):
        self.assertEqual(main.VERSION, "2.0.0-p14")
        self.assertEqual(main.health()["version"], "2.0.0-p14")

    def test_demo_mode_with_demo_keys_uses_demo(self):
        with mock.patch.dict(os.environ, {**LIVE, **DEMO, "OKX_DEMO": "true"}):
            self.assertEqual(main._okx_key_set(), "demo")
            self.assertEqual(main._okx_creds(), ("demo-k", "demo-s", "demo-p"))

    def test_demo_mode_without_demo_keys_refuses_not_fallback(self):
        """模拟盘密钥没配：返回空，不用实盘密钥代替，实盘状态拒绝下单。"""
        with mock.patch.dict(os.environ, {**LIVE, "OKX_DEMO": "true"}):
            self.assertEqual(main._okx_key_set(), "demo")
            self.assertEqual(main._okx_creds(), ("", "", ""))
        with mock.patch.dict(os.environ, {**LIVE, "OKX_DEMO": "true",
                                          "DRY_RUN": "false"}):
            with mock.patch.object(main, "_LIVE_ENABLED", True):
                st = main._live_trading_status()
        self.assertFalse(st["live_trading"])
        self.assertIn("模拟盘密钥", st["reason"])

    def test_demo_mode_with_incomplete_demo_keys_refuses(self):
        partial = {"OKX_DEMO_API_KEY": "demo-k", "OKX_DEMO_API_SECRET": "demo-s"}
        with mock.patch.dict(os.environ, {**LIVE, **partial, "OKX_DEMO": "true",
                                          "DRY_RUN": "false"}):
            self.assertEqual(main._okx_key_set(), "demo")
            self.assertNotEqual(main._okx_creds(), ("live-k", "live-s", "live-p"))
            with mock.patch.object(main, "_LIVE_ENABLED", True):
                st = main._live_trading_status()
        self.assertFalse(st["live_trading"])

    def test_demo_mode_never_leaks_live_key(self):
        """严格隔离：模拟盘模式下任何地方都不能出现实盘密钥值。"""
        with mock.patch.dict(os.environ, {**LIVE, **DEMO, "OKX_DEMO": "true"}):
            self.assertNotIn("live-k", json.dumps(main._okx_creds()))
            self.assertNotIn("live-s", json.dumps(main._okx_creds()))

    def test_live_mode_ignores_demo_keys(self):
        with mock.patch.dict(os.environ, {**LIVE, **DEMO, "OKX_DEMO": "false"}):
            self.assertEqual(main._okx_key_set(), "live")
            self.assertEqual(main._okx_creds(), ("live-k", "live-s", "live-p"))

    def test_okx_call_demo_sends_demo_key_and_header(self):
        seen = {}

        def fake_request(method, url, headers=None, data=None, timeout=None):
            seen.update(headers or {})
            seen["url"] = url
            return FakeResp({"code": "0", "data": []})

        with mock.patch.dict(os.environ, {**LIVE, **DEMO, "OKX_DEMO": "true"}):
            with mock.patch.object(main.requests, "request", side_effect=fake_request):
                r = main._okx_call("GET", "/api/v5/account/balance", {"ccy": "USDT"})
        self.assertEqual(r["code"], "0")
        self.assertEqual(seen["OK-ACCESS-KEY"], "demo-k")
        self.assertEqual(seen.get("x-simulated-trading"), "1")
        self.assertNotIn("live-k", json.dumps(seen))

    def test_okx_call_live_sends_live_key_no_demo_header(self):
        seen = {}

        def fake_request(method, url, headers=None, data=None, timeout=None):
            seen.update(headers or {})
            return FakeResp({"code": "0", "data": []})

        with mock.patch.dict(os.environ, {**LIVE, **DEMO, "OKX_DEMO": "false"}):
            with mock.patch.object(main.requests, "request", side_effect=fake_request):
                main._okx_call("GET", "/api/v5/account/balance", {"ccy": "USDT"})
        self.assertEqual(seen["OK-ACCESS-KEY"], "live-k")
        self.assertNotIn("x-simulated-trading", seen)
        self.assertNotIn("demo-k", json.dumps(seen))

    def test_status_reports_key_set_without_leaking_values(self):
        with mock.patch.dict(os.environ, {**LIVE, **DEMO, "OKX_DEMO": "true",
                                          "DRY_RUN": "false"}):
            with mock.patch.object(main, "_LIVE_ENABLED", True):
                st = main._live_trading_status()
        self.assertTrue(st["live_trading"])
        self.assertTrue(st["okx_demo"])
        self.assertEqual(st["okx_key_set"], "demo")
        blob = json.dumps(st)
        self.assertNotIn("demo-k", blob)
        self.assertNotIn("live-k", blob)

    def test_status_live_mode_reports_live_key_set(self):
        with mock.patch.dict(os.environ, {**LIVE, **DEMO, "OKX_DEMO": "false",
                                          "DRY_RUN": "false"}):
            with mock.patch.object(main, "_LIVE_ENABLED", True):
                st = main._live_trading_status()
        self.assertTrue(st["live_trading"])
        self.assertFalse(st["okx_demo"])
        self.assertEqual(st["okx_key_set"], "live")


if __name__ == "__main__":
    unittest.main()
