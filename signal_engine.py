"""NEXUS QUANT v2.0 阶段 1：多指标信号评分引擎（纯计算，不联网，不下单）。

评分满分 100，六个维度：
  趋势 25   1h/4h 同向(沿用 v1.9.5 的 20 根比较规则) + 4h EMA50 + 1h EMA20/50 排列
  动量 20   RSI(14) 健康区间 + MACD 柱方向/放大
  成交量 15 最近一根已收盘 1h 的量 / 前 20 根均量
  持仓量 15 OI 4h 变化 与价格方向是否互相确认
  资金费率 10 拥挤度：顺势方向的费率越高越拥挤
  BTC 联动 15 BTC 趋势与候选方向一致

硬性拦截（不看分数，一票否决）：
  1h/4h 不同向；4h 收盘价在 EMA50 错误一侧；RSI 过热追单；资金费率极端拥挤；
  波动过低（手续费吞掉空间）；做多时 BTC 不配合（沿用 v1.9.5 老规则）。

数据缺失（OI / 资金费率取不到）时不会补假数据：分数按“可用维度”归一化，
并在结果里标 data_complete=False。所有输入都必须是已收盘 K 线。
"""
from __future__ import annotations

import math
import os
from typing import Any, Optional

WEIGHTS = {"trend": 25, "momentum": 20, "volume": 15, "oi": 15, "funding": 10, "btc": 15}


def _env_float(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, ""))
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def min_score() -> float:
    return _env_float("SIGNAL_MIN_SCORE", 60.0)


def min_atr_pct() -> float:
    return _env_float("SIGNAL_MIN_ATR_PCT", 0.15)  # 1h ATR 占价格的百分比


def funding_block_abs() -> float:
    return _env_float("SIGNAL_FUNDING_BLOCK", 0.001)  # 与 v1.9.5 的 TG_FUNDING_MAX_ABS 一致


# ---------------------------------------------------------------- 指标
def ema_series(values: list[float], n: int) -> list[Optional[float]]:
    out: list[Optional[float]] = [None] * len(values)
    if n <= 0 or len(values) < n:
        return out
    k = 2.0 / (n + 1)
    prev = sum(values[:n]) / n
    out[n - 1] = prev
    for i in range(n, len(values)):
        prev = values[i] * k + prev * (1 - k)
        out[i] = prev
    return out


def rsi(closes: list[float], n: int = 14) -> Optional[float]:
    """Wilder RSI，返回最后一根的值；数据不足返回 None。"""
    if len(closes) < n + 1:
        return None
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    avg_g, avg_l = gains / n, losses / n
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        avg_g = (avg_g * (n - 1) + max(d, 0.0)) / n
        avg_l = (avg_l * (n - 1) + max(-d, 0.0)) / n
    if avg_l == 0:
        return 100.0 if avg_g > 0 else 50.0
    return 100.0 - 100.0 / (1.0 + avg_g / avg_l)


def atr(candles: list[dict[str, Any]], n: int = 14) -> Optional[float]:
    """Wilder ATR，返回最后一根的值（价格单位）。"""
    if len(candles) < n + 1:
        return None
    trs = []
    for i in range(1, len(candles)):
        h, l, pc = float(candles[i]["high"]), float(candles[i]["low"]), float(candles[i - 1]["close"])
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    a = sum(trs[:n]) / n
    for tr in trs[n:]:
        a = (a * (n - 1) + tr) / n
    return a


def macd_hist(closes: list[float], fast: int = 12, slow: int = 26, sig: int = 9) -> Optional[tuple[float, float]]:
    """返回 (最后一根 MACD 柱, 前一根 MACD 柱)；数据不足返回 None。"""
    f, s = ema_series(closes, fast), ema_series(closes, slow)
    macd = [a - b for a, b in zip(f, s) if a is not None and b is not None]
    sg = ema_series(macd, sig)
    hist = [m - g for m, g in zip(macd, sg) if g is not None]
    if len(hist) < 2:
        return None
    return hist[-1], hist[-2]


def volume_ratio(candles: list[dict[str, Any]], n: int = 20) -> Optional[float]:
    """最后一根已收盘 K 线成交量 / 之前 n 根均量。"""
    if len(candles) < n + 1:
        return None
    base = sum(float(x["volume"]) for x in candles[-n - 1:-1]) / n
    if base <= 0:
        return None
    return float(candles[-1]["volume"]) / base


def oi_change_pct(history: list[dict[str, Any]], bars: int = 4) -> Optional[float]:
    """history 按时间升序，元素含 oi_ccy（币本位持仓量，避免价格涨跌污染）。"""
    if not history or len(history) < bars + 1:
        return None
    a, b = float(history[-1 - bars]["oi_ccy"]), float(history[-1]["oi_ccy"])
    if a <= 0:
        return None
    return (b - a) / a * 100.0


# ---------------------------------------------------------------- BTC 上下文
def market_context(h1: list[dict[str, Any]], h4: list[dict[str, Any]]) -> dict[str, Any]:
    """BTC 趋势上下文；规则与 v1.9.5 fetch_trend 的 btc_cooperates 完全一致。"""
    if len(h1) < 21 or len(h4) < 21:
        return {"ok": False, "direction": None, "cooperates": None}
    c1, c4 = [float(x["close"]) for x in h1], [float(x["close"]) for x in h4]
    up1, up4 = c1[-1] > c1[-21], c4[-1] > c4[-21]
    return {"ok": True,
            "direction": ("LONG" if up1 else "SHORT") if up1 == up4 else None,
            "cooperates": bool(c1[-1] > c1[-21] and c4[-1] >= c4[-21]),
            "h1_up": up1, "h4_up": up4}


# ---------------------------------------------------------------- 评分
def _comp(points: float, mx: int, detail: str, available: bool = True) -> dict[str, Any]:
    return {"points": round(points, 2), "max": mx, "available": available, "detail": detail}


def score_symbol(symbol: str, h1: list[dict[str, Any]], h4: list[dict[str, Any]],
                 btc: Optional[dict[str, Any]] = None, funding: Optional[float] = None,
                 oi_change: Optional[float] = None, *, is_btc: bool = False,
                 threshold: Optional[float] = None) -> dict[str, Any]:
    thr = min_score() if threshold is None else float(threshold)
    base = {"ok": False, "symbol": symbol, "direction": None, "score": 0, "eligible": False,
            "min_score": thr, "gates": [], "components": {}, "indicators": {}, "reasons": []}
    if len(h1) < 60 or len(h4) < 55:
        return {**base, "reason": f"K 线不足（1h={len(h1)}/60，4h={len(h4)}/55），不评分"}
    c1, c4 = [float(x["close"]) for x in h1], [float(x["close"]) for x in h4]
    price = c1[-1]
    up1, up4 = c1[-1] > c1[-21], c4[-1] > c4[-21]
    if up1 != up4:
        return {**base, "ok": True, "gates": ["1h 与 4h 趋势不同向"], "reason": "1h 与 4h 趋势不同向，无方向",
                "indicators": {"price": price}}
    direction = "LONG" if up1 else "SHORT"
    sgn = 1 if direction == "LONG" else -1
    gates: list[str] = []
    comps: dict[str, dict[str, Any]] = {}

    # --- 趋势 25
    e20_1h, e50_1h = ema_series(c1, 20)[-1], ema_series(c1, 50)[-1]
    e50_4h = ema_series(c4, 50)[-1]
    pts = 10.0  # 同向本身（已是方向前提）
    notes = ["1h/4h 同向"]
    if e50_4h is not None and (c4[-1] - e50_4h) * sgn > 0:
        pts += 8
        notes.append("4h 收盘在 EMA50 顺势一侧")
    else:
        gates.append("4h 收盘价在 EMA50 逆势一侧（趋势过滤）")
    if e20_1h is not None and e50_1h is not None and (e20_1h - e50_1h) * sgn > 0:
        pts += 7
        notes.append("1h EMA20/50 顺势排列")
    comps["trend"] = _comp(pts, WEIGHTS["trend"], "；".join(notes))

    # --- 动量 20
    r = rsi(c1, 14)
    mh = macd_hist(c1)
    mp, mnotes = 0.0, []
    if r is not None:
        rr = r if direction == "LONG" else 100.0 - r  # 镜像到做多视角
        if 50 <= rr <= 70:
            mp += 10; mnotes.append(f"RSI {r:.1f} 健康")
        elif 70 < rr <= 78:
            mp += 5; mnotes.append(f"RSI {r:.1f} 偏热")
        elif 45 <= rr < 50:
            mp += 4; mnotes.append(f"RSI {r:.1f} 偏弱")
        else:
            mnotes.append(f"RSI {r:.1f} 不在加分区间")
        if rr > 80:
            gates.append(f"RSI {r:.1f} 过热，不追" + ("多" if direction == "LONG" else "空"))
    if mh is not None:
        h_now, h_prev = mh
        if h_now * sgn > 0:
            mp += 6; mnotes.append("MACD 柱顺势")
            if (h_now - h_prev) * sgn > 0:
                mp += 4; mnotes.append("MACD 柱放大")
        else:
            mnotes.append("MACD 柱逆势")
    comps["momentum"] = _comp(mp, WEIGHTS["momentum"], "；".join(mnotes) or "数据不足",
                              r is not None or mh is not None)

    # --- 成交量 15
    vr = volume_ratio(h1, 20)
    if vr is None:
        comps["volume"] = _comp(0, WEIGHTS["volume"], "成交量数据不足", False)
    else:
        vp = 15 if vr >= 2.0 else 12 if vr >= 1.5 else 8 if vr >= 1.2 else 4 if vr >= 1.0 else 0
        vnote = f"量比 {vr:.2f}"
        last = h1[-1]
        against = (float(last["close"]) - float(last["open"])) * sgn < 0
        if against and vr >= 1.5:
            vp = vp / 2.0
            vnote += "，放量但最后一根逆势，减半"
        comps["volume"] = _comp(vp, WEIGHTS["volume"], vnote)

    # --- 持仓量 15
    if oi_change is None:
        comps["oi"] = _comp(0, WEIGHTS["oi"], "OI 数据不可用", False)
    else:
        p_chg = (c1[-1] / c1[-5] - 1.0) * 100.0 if len(c1) >= 5 and c1[-5] > 0 else 0.0
        aligned = p_chg * sgn > 0
        if not aligned:
            op, onote = 0, f"价格 4h {p_chg:+.2f}% 与方向不一致，OI 不加分"
        elif oi_change >= 2.0:
            op, onote = 15, f"价格顺势且 OI 4h +{oi_change:.2f}%：新资金入场"
        elif oi_change >= 0.5:
            op, onote = 10, f"价格顺势且 OI 4h +{oi_change:.2f}%"
        elif oi_change > -0.5:
            op, onote = 6, f"OI 4h {oi_change:+.2f}% 基本持平"
        elif oi_change > -2.0:
            op, onote = 4, f"OI 4h {oi_change:+.2f}%：偏平仓行情"
        else:
            op, onote = 2, f"OI 4h {oi_change:+.2f}%：明显平仓，延续性存疑"
        comps["oi"] = _comp(op, WEIGHTS["oi"], onote)

    # --- 资金费率 10
    if funding is None:
        comps["funding"] = _comp(0, WEIGHTS["funding"], "资金费率不可用", False)
    else:
        f = funding * sgn  # 正值 = 顺势方向付费 = 拥挤
        fp = 10 if f <= 0.0001 else 7 if f <= 0.0003 else 4 if f <= 0.0005 else 1
        if f > funding_block_abs():
            gates.append(f"资金费率 {funding * 100:+.3f}% 顺势方向极端拥挤")
            fp = 0
        comps["funding"] = _comp(fp, WEIGHTS["funding"], f"资金费率 {funding * 100:+.4f}%")

    # --- BTC 联动 15
    if is_btc:
        comps["btc"] = _comp(15, WEIGHTS["btc"], "标的即 BTC，不重复计算")
    elif not btc or not btc.get("ok"):
        comps["btc"] = _comp(0, WEIGHTS["btc"], "BTC 上下文不可用", False)
        if direction == "LONG":
            gates.append("BTC 趋势未知，保守不做多")
    else:
        bd = btc.get("direction")
        if bd == direction:
            comps["btc"] = _comp(15, WEIGHTS["btc"], f"BTC 同向{direction}")
        elif bd is None:
            comps["btc"] = _comp(7, WEIGHTS["btc"], "BTC 1h/4h 不同向，中性")
        else:
            comps["btc"] = _comp(0, WEIGHTS["btc"], f"BTC 方向{bd}，与候选相反")
        if direction == "LONG" and btc.get("cooperates") is not True:
            gates.append("BTC 不配合（沿用 v1.9.5 规则：做多需要 BTC 配合）")

    # --- 波动
    a = atr(h1, 14)
    atr_pct = (a / price * 100.0) if a and price > 0 else None
    if atr_pct is not None and atr_pct < min_atr_pct():
        gates.append(f"1h 波动过低（ATR {atr_pct:.3f}% < {min_atr_pct():g}%），手续费吃掉空间")

    avail = [c for c in comps.values() if c["available"]]
    raw = sum(c["points"] for c in avail)
    mx = sum(c["max"] for c in avail)
    score = round(raw / mx * 100.0, 1) if mx else 0.0
    data_complete = all(c["available"] for c in comps.values())
    eligible = (not gates) and score >= thr
    reasons = [f"{k}:{v['detail']}" for k, v in comps.items()]
    return {"ok": True, "symbol": symbol, "direction": direction, "score": score,
            "raw_points": round(raw, 2), "max_points": mx, "data_complete": data_complete,
            "eligible": eligible, "min_score": thr, "gates": gates, "components": comps,
            "indicators": {"price": price, "rsi": None if r is None else round(r, 2),
                           "atr": a, "atr_pct": None if atr_pct is None else round(atr_pct, 4),
                           "ema20_1h": e20_1h, "ema50_1h": e50_1h, "ema50_4h": e50_4h,
                           "macd_hist": None if mh is None else mh[0],
                           "volume_ratio": None if vr is None else round(vr, 3),
                           "funding": funding, "oi_change_4h_pct": oi_change},
            "reasons": reasons}
