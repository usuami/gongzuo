"""v2.0.0-p17：策略实验室扫描范围从前 20 扩大到前 49（全部离线，不碰真 OKX）。

背景（2026-12-09 12:31 用户截图）：看板 v2 评分表显示 8 个“可开”
（SOXL 81、SNDK 77、MU 73 等），但模拟账本 0/6、实盘持仓也是空的。
根因是两条线断层：
  - v2 评分表（signal_scanner.scan）只是只读展示，引擎不从它开单；
  - 真正开模拟仓的策略实验室（_lab_scan_once）默认只扫成交额最大的
    前 20 个币（STRATEGY_SCAN_SYMBOLS 默认 20），而 SOXL 这些币成交额
    刚过 2000 万门槛、排名一百多开外，实验室根本扫不到。
    12:01 那轮实验室扫了 20 个币，0 个策略信号，0 开仓。
p17 把默认从 20 改成 49，覆盖当前全部流动性币池（与 v2 评分表同口径，
都是 get_liquid_universe() 按成交额降序），让“可开”的币进入实验室视野。
注意：扩大只是“有机会”，策略触发 + 风控预览通过了才开，不是看到就开；
实验室仍每小时只跑一次（整点后 90 秒）。
见 LOCAL-TEST-2.0.0-p17.md。
"""
import os, sys, unittest
from contextlib import contextmanager
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
from test_v200_p1_webhook import main
import strategy_lab


@contextmanager
def _no_scan_env():
    """暂时去掉 STRATEGY_SCAN_SYMBOLS，测默认值。"""
    old = os.environ.pop("STRATEGY_SCAN_SYMBOLS", None)
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("STRATEGY_SCAN_SYMBOLS", None)
        else:
            os.environ["STRATEGY_SCAN_SYMBOLS"] = old


def _candles(n=100):
    return [{"time": 1700000000 + i, "open": 1.0, "high": 1.0,
             "low": 1.0, "close": 1.0, "volume": 1.0} for i in range(n)]


class TestScanLimit(unittest.TestCase):
    def test_version_is_p17(self):
        self.assertEqual(main.VERSION, "2.0.0-p19")
        self.assertEqual(main.health()["version"], "2.0.0-p19")

    def test_default_is_120(self):  # p18：币池随流动性分档变大，默认 49 → 120
        with _no_scan_env():
            self.assertEqual(main._strategy_scan_limit(), 120)

    def test_env_override(self):
        with mock.patch.dict(os.environ, {"STRATEGY_SCAN_SYMBOLS": "30"}):
            self.assertEqual(main._strategy_scan_limit(), 30)

    def test_invalid_falls_back_to_default(self):
        with mock.patch.dict(os.environ, {"STRATEGY_SCAN_SYMBOLS": "abc"}):
            self.assertEqual(main._strategy_scan_limit(), 120)

    def test_zero_clamps_to_1(self):
        with mock.patch.dict(os.environ, {"STRATEGY_SCAN_SYMBOLS": "0"}):
            self.assertEqual(main._strategy_scan_limit(), 1)


class TestLabScanCoverage(unittest.TestCase):
    def _run_lab(self, universe_size, env=None):
        universe = [{"symbol": f"C{i:02d}USDT",
                     "notional_24h_usdt": 100_000_000 - i}
                    for i in range(universe_size)]
        patches = [
            mock.patch.object(main, "_entries_blocked", return_value=None),
            mock.patch.object(main.risk_engine, "enabled", return_value=True),
            mock.patch.object(main, "_strategy_states",
                              return_value={n: {"status": strategy_lab.ACTIVE}
                                            for n in strategy_lab.LAB}),
            mock.patch.object(main, "_strategy_trades", return_value={}),
            mock.patch.object(main.market_router, "get_liquid_universe",
                              return_value=universe),
            mock.patch.object(main.market_router, "cached_candles",
                              return_value=_candles()),
            mock.patch.object(main.market_router, "get_tickers", return_value={}),
            mock.patch.object(main.strategies, "evaluate",
                              side_effect=lambda h1, h4, active: []),
        ]
        ctx = mock.patch.dict(os.environ, env) if env else _no_scan_env()
        for p in patches:
            p.start()
        try:
            with ctx:
                out = main._lab_scan_once(499108)
        finally:
            for p in patches:
                p.stop()
        return out

    def test_default_covers_whole_pool_of_60(self):
        out = self._run_lab(60)
        self.assertIsNone(out["skipped"])
        self.assertEqual(out["symbols"], 60)
        self.assertEqual(out["signals"], 0)
        self.assertEqual(out["opened"], [])

    def test_env_limit_respected(self):
        out = self._run_lab(60, {"STRATEGY_SCAN_SYMBOLS": "5"})
        self.assertEqual(out["symbols"], 5)

    def test_small_universe_not_padded(self):
        out = self._run_lab(10)
        self.assertEqual(out["symbols"], 10)


if __name__ == "__main__":
    unittest.main()
