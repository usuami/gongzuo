"""NEXUS QUANT v2.0 阶段 5：四个策略各自的历史回测 + 样本外验证。不下单、不改参数。

完全复用 backtest_v2 的撮合、成本、风控（ATR 止损、动态仓位、组合限制、手续费/滑点/资金费），
只把“信号从哪来”换成 strategies.py。每个策略单独从空仓跑一遍（独占 5 个仓位），
前 70% 为样本内（只看，不调参），后 30% 为样本外；通过标准沿用 backtest_v2.verdict。
"""
from __future__ import annotations

import time
from bisect import bisect_right
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import backtest_v2 as bt
import strategies

H1, H4 = bt.H1, bt.H4


def build_signals(data: dict[str, dict], names: Optional[list[str]] = None,
                  progress: Optional[Callable[[str], None]] = None) -> dict[str, dict[int, list[dict]]]:
    """{策略: {决策时刻ms: [候选]}}。决策时刻 = 1h K 线收盘时刻，只用当时已收盘的 K 线。"""
    names = names or list(strategies.RULES)
    out: dict[str, dict[int, list[dict]]] = {n: {} for n in names}
    for sym, d in data.items():
        if not d.get("trade", True):
            continue
        if progress:
            progress(f"策略扫描 {sym}")
        h1, h4 = d["h1"], d["h4"]
        t4 = [x["time"] for x in h4]
        for i in range(99, len(h1)):
            now = h1[i]["time"] + H1
            j = bisect_right(t4, now - H4)
            if j < strategies.MIN_H4:
                continue
            for hit in strategies.evaluate(h1[i - 99:i + 1], h4[max(0, j - 100):j], names):
                out[hit["strategy"]].setdefault(now, []).append(
                    {"symbol": sym, "direction": hit["side"], "score": strategies.NEUTRAL_SCORE, "atr": hit["atr"]})
    return out


def run(data: dict[str, dict], capital: float, split: float = 0.7,
        progress: Optional[Callable[[str], None]] = None) -> dict[str, Any]:
    traded = [s for s, d in data.items() if d.get("trade", True)]
    starts = [d["h1"][99]["time"] + H1 for s, d in data.items() if s in traded and len(d["h1"]) > 100]
    if "BTCUSDT" not in data or not starts:
        return {"ok": False, "reason": "历史数据不足（每个币至少需要 100 根以上 1h K 线，且必须有 BTC）"}
    first, last = min(starts), max(data[s]["h1"][-1]["time"] for s in traded) + H1
    first = max(first, data["BTCUSDT"]["h4"][min(54, len(data["BTCUSDT"]["h4"]) - 1)]["time"] + H4)
    if last - first < 300 * H1:
        return {"ok": False, "reason": "热身后可回测区间不足 300 小时，请增加天数"}
    cut = first + int((last - first) * split) // H1 * H1
    signals = build_signals(data, progress=progress)
    results = {}
    for name, sigs in signals.items():
        if progress:
            progress(f"回测 {name}")
        ins = bt.simulate(data, sigs, first, cut, capital, 0.0)
        oos = bt.simulate(data, sigs, cut, last, capital, 0.0)
        v = bt.verdict(oos)
        results[name] = {"in_sample": ins, "out_of_sample": oos, "verdict": v,
                         "passed": v["passed"], "result": v["result"]}
    return {"ok": True, "engine": "v2.0-phase5", "generated_at": datetime.now(timezone.utc).isoformat(),
            "symbols": traded, "capital_usdt": capital, "split": split, "split_date": bt._iso(cut)[:10],
            "criteria": bt.CRITERIA, "strategies": results,
            "limitations": [
                "每个策略独占 5 个仓位单独回测；模拟盘里四个策略共用同一个账本和仓位上限，实际成交会少于回测",
                "没有历史 OI，没有历史买卖价差，未做流动性过滤；币种是按现在挑的，存在幸存者偏差",
                "4 个策略 × 同一段历史，总会有 1～2 个“看起来不错”的，这是挑选偏差，不是证据；以后续模拟盘样本为准",
                "1h K 线看不到根内走势顺序：止损优先，跟踪止损从下一根生效",
                "回测只覆盖最近一段行情，换了行情风格结论可能失效"]}


def run_live(symbols: list[str], days: int, capital: float,
             progress: Optional[Callable[[str], None]] = None) -> dict[str, Any]:
    return {**run(bt.load_data(symbols, days, progress), capital, progress=progress), "days": days}
