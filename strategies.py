"""NEXUS QUANT v2.0 阶段 5：四个相互竞争的策略（纯计算，不联网、不下单、不写库）。

每个策略只看“已收盘”的 1h / 4h K 线，输出方向或 None。止损、止盈、仓位一律走
risk_engine（ATR 止损、动态仓位、组合限制），策略之间唯一的差别就是“什么时候进场”。

  trend_breakout    趋势突破：4h 趋势同向，1h 收盘突破前 20 根高/低点，放量，RSI 不过热
  pullback_confirm  回踩确认：4h 趋势同向，1h 回踩 EMA20 附近后收出同向确认 K 线
  momentum          动量：MACD 柱同向放大，RSI 在动量区，价格在 EMA20/50 的同向一侧
  range_reversal    震荡反转：4h 无趋势（贴近 EMA50 且 EMA50 走平），1h 触及布林带外侧后反向收线

这些规则是常见的教科书写法，不是“已经验证有效”的策略；有没有用只能靠回测 + 模拟盘统计来判断。
策略没有评分，模拟盘和回测统一用 NEUTRAL_SCORE 决定仓位系数和 TP2 倍数，保证两边口径一致。
"""
from __future__ import annotations

from typing import Any, Optional

import signal_engine as se

NEUTRAL_SCORE = 70.0  # → 仓位系数 ×0.75、TP2=2.5R（与 risk_engine 的分档一致）
NAMES = {
    "trend_breakout": "趋势突破",
    "pullback_confirm": "回踩确认",
    "momentum": "动量",
    "range_reversal": "震荡反转",
}
MIN_H1, MIN_H4 = 60, 55


def _trend4(h4: list[dict[str, Any]]) -> Optional[str]:
    """4h 趋势：收盘在 EMA50 同侧，且 EMA50 近 5 根朝同方向移动。"""
    closes = [float(x["close"]) for x in h4]
    e = se.ema_series(closes, 50)
    if e[-1] is None or e[-6] is None:
        return None
    if closes[-1] > e[-1] and e[-1] > e[-6]:
        return "LONG"
    if closes[-1] < e[-1] and e[-1] < e[-6]:
        return "SHORT"
    return None


def _ctx(h1: list[dict[str, Any]], h4: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if len(h1) < MIN_H1 or len(h4) < MIN_H4:
        return None
    c1 = [float(x["close"]) for x in h1]
    atr = se.atr(h1, 14)
    price = c1[-1]
    if not atr or price <= 0 or atr / price * 100 < se.min_atr_pct():
        return None  # 波动太低，手续费吃掉空间；与评分引擎的硬性拦截一致
    return {"c1": c1, "price": price, "atr": atr, "rsi": se.rsi(c1, 14),
            "e20": se.ema_series(c1, 20)[-1], "e50": se.ema_series(c1, 50)[-1],
            "vol": se.volume_ratio(h1, 20), "trend4": _trend4(h4)}


def trend_breakout(h1, h4, x) -> Optional[tuple[str, str]]:
    side = x["trend4"]
    if side is None or x["rsi"] is None or x["vol"] is None or x["vol"] < 1.3:
        return None
    prev = h1[-21:-1]
    if side == "LONG" and x["price"] > max(float(b["high"]) for b in prev) and x["rsi"] <= 75:
        return side, "收盘突破前 20 根高点，放量，4h 上行"
    if side == "SHORT" and x["price"] < min(float(b["low"]) for b in prev) and x["rsi"] >= 25:
        return side, "收盘跌破前 20 根低点，放量，4h 下行"
    return None


def pullback_confirm(h1, h4, x) -> Optional[tuple[str, str]]:
    side, e20, e50 = x["trend4"], x["e20"], x["e50"]
    if side is None or e20 is None or e50 is None or x["rsi"] is None:
        return None
    last = h1[-1]
    bull = float(last["close"]) > float(last["open"])
    recent = h1[-5:]
    if side == "LONG" and e20 > e50 and 40 <= x["rsi"] <= 65 and bull and x["price"] > e20 \
            and min(float(b["low"]) for b in recent) <= e20 + 0.25 * x["atr"]:
        return side, "回踩 EMA20 后收阳确认，4h 上行"
    if side == "SHORT" and e20 < e50 and 35 <= x["rsi"] <= 60 and not bull and x["price"] < e20 \
            and max(float(b["high"]) for b in recent) >= e20 - 0.25 * x["atr"]:
        return side, "反抽 EMA20 后收阴确认，4h 下行"
    return None


def momentum(h1, h4, x) -> Optional[tuple[str, str]]:
    e20, e50, rsi = x["e20"], x["e50"], x["rsi"]
    m = se.macd_hist(x["c1"])
    if m is None or e20 is None or e50 is None or rsi is None or x["vol"] is None or x["vol"] < 1.0:
        return None
    hist, prev = m
    if hist > 0 and hist > prev and 55 <= rsi <= 72 and x["price"] > e20 > e50 and x["trend4"] != "SHORT":
        return "LONG", "MACD 柱为正且放大，RSI 在动量区，站上 EMA20/50"
    if hist < 0 and hist < prev and 28 <= rsi <= 45 and x["price"] < e20 < e50 and x["trend4"] != "LONG":
        return "SHORT", "MACD 柱为负且放大，RSI 在动量区，跌破 EMA20/50"
    return None


def range_reversal(h1, h4, x) -> Optional[tuple[str, str]]:
    c4 = [float(b["close"]) for b in h4]
    e4 = se.ema_series(c4, 50)
    atr4 = se.atr(h4, 14)
    if e4[-1] is None or e4[-6] is None or not atr4 or x["rsi"] is None:
        return None
    # 只在“没有趋势”的环境里做：价格贴着 4h EMA50，且 EMA50 近 5 根几乎走平
    if abs(c4[-1] - e4[-1]) > 1.5 * atr4 or abs(e4[-1] - e4[-6]) > 1.0 * atr4:
        return None
    window = x["c1"][-20:]
    mid = sum(window) / 20
    sd = (sum((v - mid) ** 2 for v in window) / 20) ** 0.5
    if sd <= 0:
        return None
    # 阈值校准（v2.0.0-p6）：原来 2σ + RSI 30/70 在合成数据上几乎不触发
    # （每 2000 根 K 线只触发 0~1 次，策略永远攒不够晋级样本）。
    # 三个条件本身是反相关的（RSI 极端时当根 K 线通常是同向而非反向收线），
    # 所以 2σ 改为 1.5σ、RSI 30/70 改为 35/65 后，触发率约 0.6%/根，
    # 与趋势突破（约 0.6~0.8%/根）同量级；策略本身的形态（震荡市 + 触带 + 超买超卖 + 反向收线）没变。
    last = h1[-1]
    bull = float(last["close"]) > float(last["open"])
    if x["price"] < mid - 1.5 * sd and x["rsi"] < 35 and bull:
        return "LONG", "震荡市下破布林下轨、RSI 超卖后收阳"
    if x["price"] > mid + 1.5 * sd and x["rsi"] > 65 and not bull:
        return "SHORT", "震荡市上破布林上轨、RSI 超买后收阴"
    return None


RULES = {"trend_breakout": trend_breakout, "pullback_confirm": pullback_confirm,
         "momentum": momentum, "range_reversal": range_reversal}


def evaluate(h1: list[dict[str, Any]], h4: list[dict[str, Any]],
             names: Optional[list[str]] = None) -> list[dict[str, Any]]:
    """对一个币在“当前已收盘”的数据上跑策略，返回触发的信号列表（可能为空）。

    同一个币如果两个策略给出相反方向，说明信息互相矛盾，全部丢弃（conflict）。
    """
    x = _ctx(h1, h4)
    if x is None:
        return []
    out = []
    for name in names or list(RULES):
        hit = RULES[name](h1, h4, x)
        if hit:
            out.append({"strategy": name, "side": hit[0], "reason": hit[1], "atr": x["atr"], "price": x["price"]})
    if len({s["side"] for s in out}) > 1:
        return []
    return out
