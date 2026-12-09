"""NEXUS QUANT 候选筛选器（只出报告，不下单、不改任何参数、不接入开仓）。

目的：不再在同一段历史上轮流试指标（那只是过拟合），而是把候选和判定规则事先写死，只跑一次，
看“不带止损止盈的毛收益”能不能盖过交易成本。规则（全部写死，改动会改变 DEFINITION_HASH，
测试会失败，必须有意识地升版本号）：

  1. 先不看止损止盈：入场 = 信号 K 线的下一根开盘，固定持有 N 根，出场 = 持有期后的开盘；
     毛收益 = 方向 × (出场价 / 入场价 − 1)；成本 = 往返手续费 + 滑点（默认 0.14%）。
  2. 通过 = 全部满足：
       · 平均毛收益 > 2 倍成本（成本 0.14% 时即 > 0.28%/笔）
       · 前后两半（按入场时间对半）扣成本后的平均收益都为正
       · 扣成本后平均收益的 t 值 > 3（同时试了多个候选，门槛比 2 高）
       · 至少 100 笔、30 个独立时间块（样本不够只能判“样本不足”，不能判通过）
  3. t 值按“时间块聚类”算：同一时间块里的交易（几个币同涨同跌、持有期重叠）算一个整体，
     不把它们当独立样本——否则 n 被吹大、t 被高估。块长 = 持有期 + 1 天。
  4. 零个候选通过 → 结论是“先停下，不继续加功能，也不要上实盘”。通过也只代表进入下一关
     （前向模拟盘验证），不代表能赚钱：同时试了 K 个候选，仍可能是运气。

候选（每个只有一个“主判定持有期”，其余持有期只作参考、不参与通过判定）：
  C1A 日线突破：收盘突破前 20 日收盘高/低点，顺势，持有 2 天
  C1B 4h 突破：收盘突破前 42 根（7 天）4h 收盘高/低点，顺势，持有 48 小时
  C2  1h 极端波动后回归：单根 1h 涨跌幅 ≥ 3 倍前 72 根标准差，逆向，持有 4 小时
  C3  跨币种动量：每 7 天按近 7 日涨幅排名，做多前 20%、做空后 20%，持有 7 天
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import risk_engine

VERSION = "screener-v1"
HOUR_MS, DAY_MS = 3_600_000, 86_400_000
BAR_MS = {"1h": HOUR_MS, "4h": 4 * HOUR_MS, "1d": DAY_MS}

CANDIDATES: dict[str, dict[str, Any]] = {
    "C1A_daily_breakout": {"label": "日线 20 日突破，持有 2 天", "kind": "breakout", "bar": "1d",
                           "lookback": 20, "hold": 2, "info_holds": [1, 3], "block_days": 3},
    "C1B_h4_breakout": {"label": "4h 突破前 7 天，持有 48 小时", "kind": "breakout", "bar": "4h",
                        "lookback": 42, "hold": 12, "info_holds": [6, 18], "block_days": 3},
    "C2_h1_extreme_reversal": {"label": "1h 极端波动（≥3σ）后回归，持有 4 小时", "kind": "reversal", "bar": "1h",
                               "window": 72, "z": 3.0, "hold": 4, "info_holds": [2, 8], "block_days": 1},
    "C3_xsec_momentum_7d": {"label": "跨币种 7 日动量（多前 20%/空后 20%），持有 7 天", "kind": "xsec", "bar": "1d",
                            "lookback": 7, "hold": 7, "step": 7, "frac": 0.2, "min_universe": 10,
                            "info_variants": [{"hold": 1, "step": 1}], "block_days": 7},
}
CRITERIA = {"hurdle_mult": 2.0, "t_min": 3.0, "min_trades": 100, "min_blocks": 30}


def _definition_hash() -> str:
    blob = json.dumps({"v": VERSION, "c": CANDIDATES, "k": CRITERIA}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


DEFINITION_HASH = _definition_hash()
FROZEN_HASH = "f3c80cff69988a6e"  # 冻结值：改了候选或规则必须同时有意识地更新它（并升 VERSION），测试会拦住随手修改


def frozen_ok() -> bool:
    return DEFINITION_HASH == FROZEN_HASH


def round_trip_cost() -> float:
    """往返成本（小数）：2 × (手续费 + 滑点)。默认 0.14%。"""
    return 2 * (risk_engine.FEE_PER_SIDE + risk_engine.config()["slippage_per_side"])


# ---------------------------------------------------------------- 事件（信号 → 不带止损止盈的收益）
def _contig(times: list[int], a: int, b: int, bar_ms: int) -> bool:
    return times[b] - times[a] == (b - a) * bar_ms


def _hours(bar: str, hold: int) -> str:
    return f"{hold * BAR_MS[bar] // HOUR_MS}h"


def _make_event(sym: str, side: int, times: list[int], opens: list[float], ie: int, spec: dict[str, Any],
                holds: list[int]) -> Optional[dict[str, Any]]:
    bar_ms = BAR_MS[spec["bar"]]
    r: dict[str, float] = {}
    for h in holds:
        ix = ie + h
        if ix >= len(times) or not _contig(times, ie, ix, bar_ms) or opens[ie] <= 0:
            if h == spec["hold"]:
                return None
            continue
        r[_hours(spec["bar"], h)] = side * (opens[ix] / opens[ie] - 1)
    r["primary"] = r[_hours(spec["bar"], spec["hold"])]
    return {"t": times[ie], "sym": sym, "side": side, "r": r}


def breakout_events(sym: str, bars: list[dict[str, Any]], spec: dict[str, Any]) -> list[dict[str, Any]]:
    """收盘突破前 lookback 根收盘的最高/最低价 → 顺势；入场下一根开盘；同币持有期内不重复入场。"""
    times, opens = [b["time"] for b in bars], [float(b["open"]) for b in bars]
    closes = [float(b["close"]) for b in bars]
    lb, hold, bar_ms = spec["lookback"], spec["hold"], BAR_MS[spec["bar"]]
    holds = [hold] + list(spec.get("info_holds", []))
    out, busy_until = [], -1
    for i in range(lb, len(bars) - 1):
        ie = i + 1
        if ie <= busy_until or not _contig(times, i, ie, bar_ms):
            continue
        prev = closes[i - lb:i]
        side = 1 if closes[i] > max(prev) else -1 if closes[i] < min(prev) else 0
        if not side:
            continue
        ev = _make_event(sym, side, times, opens, ie, spec, holds)
        if ev:
            out.append(ev)
            busy_until = ie + hold - 1
    return out


def reversal_events(sym: str, bars: list[dict[str, Any]], spec: dict[str, Any]) -> list[dict[str, Any]]:
    """单根涨跌幅绝对值 ≥ z × 前 window 根涨跌幅标准差 → 逆向；入场下一根开盘。"""
    times, opens = [b["time"] for b in bars], [float(b["open"]) for b in bars]
    closes = [float(b["close"]) for b in bars]
    w, z, hold, bar_ms = spec["window"], spec["z"], spec["hold"], BAR_MS[spec["bar"]]
    holds = [hold] + list(spec.get("info_holds", []))
    ret = [0.0] + [closes[i] / closes[i - 1] - 1 if closes[i - 1] > 0 else 0.0 for i in range(1, len(closes))]
    s1 = [0.0]
    s2 = [0.0]
    for x in ret:
        s1.append(s1[-1] + x)
        s2.append(s2[-1] + x * x)
    out, busy_until = [], -1
    for i in range(w + 1, len(bars) - 1):
        ie = i + 1
        if ie <= busy_until or not _contig(times, i, ie, bar_ms):
            continue
        n1, n2 = s1[i] - s1[i - w], s2[i] - s2[i - w]  # 前 w 个收益 ret[i-w .. i-1] 的和与平方和
        var = max(0.0, n2 / w - (n1 / w) ** 2)
        sd = math.sqrt(var)
        if sd <= 0 or abs(ret[i]) < z * sd:
            continue
        ev = _make_event(sym, -1 if ret[i] > 0 else 1, times, opens, ie, spec, holds)
        if ev:
            out.append(ev)
            busy_until = ie + hold - 1
    return out


def xsec_events(daily: dict[str, list[dict[str, Any]]], spec: dict[str, Any],
                hold: Optional[int] = None, step: Optional[int] = None) -> list[dict[str, Any]]:
    """跨币种动量：每 step 天在日线收盘后按近 lookback 日涨幅排名，多前 frac、空后 frac；
    下一天开盘入场，持有 hold 天后开盘出场。每条腿一个事件。"""
    lb, frac, min_u = spec["lookback"], spec["frac"], spec["min_universe"]
    hold, step = hold or spec["hold"], step or spec["step"]
    by = {s: {b["time"]: b for b in bars} for s, bars in daily.items()}
    days = sorted({t for m in by.values() for t in m})
    if not days:
        return []
    out = []
    t = days[0] + lb * DAY_MS
    while t + (1 + hold) * DAY_MS <= days[-1]:
        mom = []
        for s, m in by.items():
            now, past, ent, ext = m.get(t), m.get(t - lb * DAY_MS), m.get(t + DAY_MS), m.get(t + (1 + hold) * DAY_MS)
            if now and past and ent and ext and past["close"] > 0 and ent["open"] > 0:
                mom.append((now["close"] / past["close"] - 1, s, ent["open"], ext["open"]))
        if len(mom) >= min_u:
            mom.sort()
            k = max(1, int(len(mom) * frac))
            for side, picks in ((1, mom[-k:]), (-1, mom[:k])):
                for _, s, eo, xo in picks:
                    r = side * (xo / eo - 1)
                    out.append({"t": t + DAY_MS, "sym": s, "side": side, "r": {"primary": r, f"{hold * 24}h": r}})
        t += step * DAY_MS
    return out


# ---------------------------------------------------------------- 统计
def summarize(events: list[dict[str, Any]], key: str, cost: float, block_days: int,
              span: tuple[int, int]) -> dict[str, Any]:
    """毛收益 / 净收益 / 时间块聚类 t 值 / 前后两半 / 多空拆分。key 指用哪个持有期的收益。"""
    rows = [e for e in events if key in e["r"]]
    n = len(rows)
    if n == 0:
        return {"n": 0, "blocks": 0}
    gross = [e["r"][key] for e in rows]
    net = [g - cost for g in gross]
    xbar = sum(net) / n
    blocks: dict[int, float] = {}
    for e, x in zip(rows, net):
        b = e["t"] // (block_days * DAY_MS)
        blocks[b] = blocks.get(b, 0.0) + (x - xbar)
    g = len(blocks)
    t = None
    if g >= 2:
        var = g / (g - 1) * sum(s * s for s in blocks.values()) / (n * n)
        if var > 0:
            t = xbar / math.sqrt(var)
    naive = None
    if n > 1:
        sd = math.sqrt(sum((x - xbar) ** 2 for x in net) / (n - 1))
        naive = xbar / (sd / math.sqrt(n)) if sd > 0 else None
    mid = (span[0] + span[1]) / 2
    halves = []
    for sel in ([x for e, x in zip(rows, net) if e["t"] < mid], [x for e, x in zip(rows, net) if e["t"] >= mid]):
        halves.append({"n": len(sel), "mean_net_pct": round(sum(sel) / len(sel) * 100, 4) if sel else None})
    side = {}
    for name, sg in (("long", 1), ("short", -1)):
        sel = [x for e, x in zip(rows, gross) if e["side"] == sg]
        side[name] = {"n": len(sel), "mean_gross_pct": round(sum(sel) / len(sel) * 100, 4) if sel else None}
    per_sym: dict[str, float] = {}
    for e, x in zip(rows, gross):
        per_sym[e["sym"]] = per_sym.get(e["sym"], 0.0) + x
    tot = sum(per_sym.values())
    best = max(per_sym, key=lambda s: per_sym[s])
    return {"n": n, "blocks": g, "mean_gross_pct": round(sum(gross) / n * 100, 4), "mean_net_pct": round(xbar * 100, 4),
            "hit_pct": round(sum(x > 0 for x in net) / n * 100, 1),
            "t_net": round(t, 2) if t is not None else None, "t_net_naive": round(naive, 2) if naive is not None else None,
            "halves": halves, "by_side": side,
            "top_symbol": {"symbol": best, "share_of_total_gross": round(per_sym[best] / tot, 3) if tot > 0 else None}}


def judge(s: dict[str, Any], cost: float) -> dict[str, Any]:
    """按事先写死的规则判定。样本不够 → 样本不足（不能通过）。"""
    c = CRITERIA
    if s["n"] == 0:
        return {"status": "样本不足", "checks": [], "passed": False}
    h1, h2 = s["halves"]
    checks = [
        {"name": f"平均毛收益 > {c['hurdle_mult']:g} 倍成本（{c['hurdle_mult'] * cost * 100:.2f}%）",
         "ok": s["mean_gross_pct"] > c["hurdle_mult"] * cost * 100, "detail": f"{s['mean_gross_pct']}%"},
        {"name": "前后两半扣成本后都为正",
         "ok": all(h["n"] > 0 and h["mean_net_pct"] > 0 for h in s["halves"]),
         "detail": f"{h1['mean_net_pct']}% / {h2['mean_net_pct']}%（{h1['n']} / {h2['n']} 笔）"},
        {"name": f"扣成本后 t 值 > {c['t_min']:g}（时间块聚类）",
         "ok": s["t_net"] is not None and s["t_net"] > c["t_min"],
         "detail": f"t={s['t_net']}（不聚类的 t={s['t_net_naive']}，被高估）"},
    ]
    enough = s["n"] >= c["min_trades"] and s["blocks"] >= c["min_blocks"]
    size = {"name": f"样本：≥ {c['min_trades']} 笔、≥ {c['min_blocks']} 个独立时间块", "ok": enough,
            "detail": f"{s['n']} 笔 / {s['blocks']} 块"}
    ok = all(x["ok"] for x in checks) and enough
    return {"status": "通过" if ok else "样本不足" if not enough else "未通过", "checks": checks + [size], "passed": ok}


# ---------------------------------------------------------------- 取数 + 编排
Loader = Callable[[str, str, int], list[dict[str, Any]]]


def _default_loader(sym: str, interval: str, start_ms: int) -> list[dict[str, Any]]:
    import market_router
    return market_router.get_history_candles(sym, interval, start_ms)


def collect(symbols: list[str], days: int, loader: Loader, now_ms: int,
            progress: Optional[Callable[[str], None]] = None) -> dict[str, Any]:
    """逐币下载、逐币出事件，只保留紧凑结果（日线 + 事件），不把全部 1h K 线留在内存里（512MB 实例）。"""
    start = now_ms - days * DAY_MS
    ev: dict[str, list] = {k: [] for k, v in CANDIDATES.items() if v["kind"] != "xsec"}
    daily: dict[str, list] = {}
    skipped: list[dict[str, str]] = []
    for i, sym in enumerate(symbols, 1):
        if progress:
            progress(f"下载并计算 {sym}（{i}/{len(symbols)}）")
        try:
            d1 = loader(sym, "1d", start - 60 * DAY_MS)
            if sum(1 for b in d1 if b["time"] >= start) < days * 0.8:
                skipped.append({"symbol": sym, "reason": "上市时间不够，历史不足"})
                continue
            daily[sym] = [b for b in d1]
            for name, spec in CANDIDATES.items():
                if spec["kind"] == "xsec":
                    continue
                warm = (spec.get("lookback") or spec.get("window")) + 5
                bars = d1 if spec["bar"] == "1d" else loader(sym, spec["bar"], start - warm * BAR_MS[spec["bar"]])
                fn = breakout_events if spec["kind"] == "breakout" else reversal_events
                ev[name] += [e for e in fn(sym, bars, spec) if e["t"] >= start]
                del bars
        except Exception as exc:
            skipped.append({"symbol": sym, "reason": f"{type(exc).__name__}: {exc}"[:120]})
    for name, spec in CANDIDATES.items():
        if spec["kind"] == "xsec":
            ev[name] = [e for e in xsec_events(daily, spec) if e["t"] >= start]
    return {"events": ev, "daily": daily, "skipped": skipped, "start": start}


def evaluate(col: dict[str, Any], now_ms: int) -> list[dict[str, Any]]:
    cost, span, out = round_trip_cost(), (col["start"], now_ms), []
    for name, spec in CANDIDATES.items():
        s = summarize(col["events"][name], "primary", cost, spec["block_days"], span)
        item: dict[str, Any] = {"name": name, "label": spec["label"], "primary": s, **judge(s, cost)}
        info = []
        if spec["kind"] != "xsec":
            for h in spec.get("info_holds", []):
                key = _hours(spec["bar"], h)
                info.append({"label": f"持有 {key}（仅参考）", "stats": summarize(col["events"][name], key, cost, spec["block_days"], span)})
        else:
            for v in spec.get("info_variants", []):
                alt = [e for e in xsec_events(col["daily"], spec, v["hold"], v["step"]) if e["t"] >= col["start"]]
                info.append({"label": f"每 {v['step']} 天调仓、持有 {v['hold']} 天（仅参考）",
                             "stats": summarize(alt, "primary", cost, max(1, v["hold"] + 1), span)})
        item["informational"] = info
        out.append(item)
    return out


def verdict(cands: list[dict[str, Any]]) -> dict[str, Any]:
    passed = [c for c in cands if c["passed"]]
    k = len(cands)
    if not passed:
        return {"passed": [], "stop_rule": True,
                "text": "没有候选通过筛选。按事先定好的止损线：先停下，不继续加功能，也不要上实盘。"
                        "（不要回头改候选或阈值再跑一遍，那就又变成在同一段历史上试到赚钱为止。）"}
    return {"passed": [c["name"] for c in passed], "stop_rule": False,
            "text": f"{'、'.join(c['name'] for c in passed)} 通过筛选。这只代表进入下一关（前向模拟盘验证，攒够独立样本），"
                    f"不代表能赚钱：同时试了 {k} 个候选，仍可能是运气；多空拆分里如果利润几乎全来自一边，"
                    "很可能只是这段行情的方向红利。"}


LIMITATIONS = [
    "币池是“现在”流动性最好的币，存在幸存者偏差（退市/下架的币不在里面）",
    "没有计入资金费：持有 1～7 天时多空各自会收付几次，量级约每 8 小时 ±0.01%，需要单独评估",
    "成本按往返 0.14%（吃单手续费 + 滑点估计）；改用挂单手续费更低，但有成交不了的风险，本筛选器没有模拟",
    "入场按下一根开盘、出场按持有期后的开盘，没有模拟盘口深度和冲击成本",
    "只看最近 days 天一段行情，不是前向检验；通过筛选也必须再做前向模拟盘验证",
    "C3 的“时间块”是调仓周期，样本数只有约 52 个；t>3 对它本来就很苛刻，这是有意的",
]


def run(symbols: list[str], days: int, loader: Optional[Loader] = None,
        progress: Optional[Callable[[str], None]] = None, now_ms: Optional[int] = None) -> dict[str, Any]:
    if not frozen_ok():
        return {"ok": False, "reason": "候选/规则的定义与冻结值不一致：筛选器规则不允许随手修改"}
    now_ms = now_ms or int(time.time() * 1000) // DAY_MS * DAY_MS
    col = collect(symbols, days, loader or _default_loader, now_ms, progress)
    if len(col["daily"]) < CANDIDATES["C3_xsec_momentum_7d"]["min_universe"]:
        return {"ok": False, "reason": f"可用币太少（{len(col['daily'])} 个），跨币种动量至少要 "
                                       f"{CANDIDATES['C3_xsec_momentum_7d']['min_universe']} 个", "skipped": col["skipped"]}
    cands = evaluate(col, now_ms)
    return {"ok": True, "engine": VERSION, "definition_hash": DEFINITION_HASH,
            "generated_at": datetime.now(timezone.utc).isoformat(), "days": days, "symbols": list(col["daily"]),
            "skipped": col["skipped"], "cost_round_trip_pct": round(round_trip_cost() * 100, 3),
            "criteria": CRITERIA, "candidates": cands, "verdict": verdict(cands), "limitations": LIMITATIONS}
