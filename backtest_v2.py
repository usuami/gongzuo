"""NEXUS QUANT v2.0 阶段 3：组合级历史回测 + 样本外验证。不下单。

直接复用模拟盘的 signal_engine（评分）与 risk_engine（价位、仓位、组合限制、跟踪止损）。
防偷看未来：第 i 根 1h 收盘后只能看到当时已收盘的 K 线和已结算的资金费率，下一根开盘成交。
同一根 K 线内同时碰到止损和止盈时，按止损处理。

命令行：python backtest_v2.py --symbols BTCUSDT,ETHUSDT,SOLUSDT --days 180 --capital 15
"""
from __future__ import annotations

import argparse
import json
import math
import time
from bisect import bisect_right
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import market_router
import risk_engine
import signal_engine

H1, H4, H8 = 3_600_000, 4 * 3_600_000, 8 * 3_600_000
BASE_RISK, MAX_LEVERAGE, MAX_POSITIONS = 0.04, 20, 5  # 实盘上限，与 main.py 一致（测试里校验）；模拟盘/回测 v2.0.0-p7 起不设上限
ASSUMED_FUNDING = 0.0001   # 没有历史费率的时段：每 8h 按持仓方向付 0.01%（保守）
GRID_SCORE = (60.0, 70.0, 80.0)
GRID_ATR = (1.5, 2.0, 2.5)
CRITERIA = {"min_trades": 30, "min_profit_factor": 1.10, "max_drawdown_pct": 12.0}
DEFAULT_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT"]


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()


# ---------------------------------------------------------------- 信号
def build_signals(data: dict[str, dict], progress: Optional[Callable[[str], None]] = None) -> dict[int, list[dict]]:
    """返回 {决策时刻ms: [无硬性拦截的候选]}。决策时刻 = 1h K 线收盘时刻。"""
    btc = data["BTCUSDT"]
    b1t = [x["time"] for x in btc["h1"]]
    b4t = [x["time"] for x in btc["h4"]]
    out: dict[int, list[dict]] = {}
    ctx_cache: dict[int, dict] = {}
    for sym, d in data.items():
        if not d.get("trade", True):
            continue
        if progress:
            progress(f"评分 {sym}")
        h1, h4 = d["h1"], d["h4"]
        t4 = [x["time"] for x in h4]
        ft = [t for t, _ in d.get("funding", [])]
        for i in range(99, len(h1)):
            now = h1[i]["time"] + H1
            j = bisect_right(t4, now - H4)  # 只取收盘时刻 <= now 的 4h
            if j < 55:
                continue
            if now not in ctx_cache:
                a, b = bisect_right(b1t, now - H1), bisect_right(b4t, now - H4)
                ctx_cache[now] = signal_engine.market_context(btc["h1"][max(0, a - 100):a],
                                                              btc["h4"][max(0, b - 100):b])
            k = bisect_right(ft, now) - 1
            funding = d["funding"][k][1] if k >= 0 and now - ft[k] <= H8 + H1 else None
            r = signal_engine.score_symbol(sym, h1[i - 99:i + 1], h4[max(0, j - 100):j], ctx_cache[now],
                                           funding, None, is_btc=(sym == "BTCUSDT"), threshold=0)
            if r.get("direction") and not r.get("gates") and r["indicators"].get("atr"):
                out.setdefault(now, []).append({"symbol": sym, "direction": r["direction"],
                                                "score": r["score"], "atr": r["indicators"]["atr"]})
    return out


# ---------------------------------------------------------------- 仓位（与 main._build_order_preview 同一算法）
def size_position(entry: float, stop: float, equity: float, risk_usdt: float, max_notional: float,
                  rules: Optional[dict], target_leverage: Optional[float] = None) -> Optional[tuple[float, float]]:
    """返回 (数量, TP1 数量)；张数不足返回 None。

    默认按风险预算算名义价值，杠杆超 20x 返回 None（实盘规则）。
    target_leverage 给定时（v2.0.0-p7 模拟盘）：名义价值直接 = 目标杠杆 ×
    权益，不做杠杆上限拒绝。"""
    loss_frac = abs(entry - stop) / entry + risk_engine.cost_rate() * (entry + stop) / entry
    if target_leverage is not None:
        notional = min(target_leverage * equity, max_notional)
    else:
        notional = min(min(risk_usdt, equity * BASE_RISK) / loss_frac, max_notional)
        if notional / equity > MAX_LEVERAGE + 1e-9:
            return None
    if not rules:
        return notional / entry, notional / entry / 2
    ct, lot, minsz = rules["ctVal"], rules["lotSz"], rules["minSz"]
    contracts = math.floor(notional / (ct * entry) / lot + 1e-10) * lot
    half = math.floor((contracts / 2) / lot) * lot
    if contracts < minsz or half < minsz:
        return None
    return contracts * ct, half * ct


# ---------------------------------------------------------------- 组合模拟
def simulate(data: dict[str, dict], signals: dict[int, list[dict]], start: int, end: int,
             capital: float, min_score: float, live_rules: bool = False) -> dict[str, Any]:
    """在 [start, end) 内从空仓开始跑一遍；结束时按最后收盘价强制平仓。

    live_rules=True：按实盘规则——4% 风险预算定仓位、杠杆 ≤20x、最多 5 仓、
    保留回撤/当日亏损/组合风险限制。False：与模拟盘 p7 一致（目标杠杆、无上限）。"""
    slip = risk_engine.config()["slippage_per_side"]
    fee = risk_engine.FEE_PER_SIDE
    bars = {s: {x["time"]: x for x in d["h1"]} for s, d in data.items() if d.get("trade", True)}
    funding = {s: dict(d.get("funding", [])) for s, d in data.items()}
    times = sorted({t for b in bars.values() for t in b if start <= t < end})
    positions: list[dict] = []
    events: list[dict] = []
    opened: dict[str, dict] = {}
    curve: list[float] = []
    totals = {"fees": 0.0, "slippage": 0.0, "funding": 0.0}
    counts = {"signals": 0, "rejected_risk": 0, "rejected_size": 0, "funding_charges": 0, "funding_assumed": 0}

    def close(p: dict, qty: float, ref: float, now: int, name: str) -> None:
        sgn = 1 if p["side"] == "LONG" else -1
        px = ref * (1 - sgn * slip)
        gross = (px - p["entry"]) * qty * sgn
        cost = (p["entry"] + px) * qty * fee
        p["realized_pnl"] += gross
        p["fees_paid"] += cost
        p["remaining_qty"] = max(0.0, p["remaining_qty"] - qty)
        totals["fees"] += cost
        totals["slippage"] += (ref + p["ref_entry"]) * qty * slip
        events.append({"event": name, "created_at": _iso(now), "detail": {"gross_pnl": gross, "fee": cost}})
        if p["remaining_qty"] <= p["quantity"] * 1e-9:
            p.update(status="CLOSED", closed_at=_iso(now), exit_reason=name, remaining_qty=0.0)
            opened.pop(p["symbol"], None)

    for t in times:
        # 1) 上一根收盘时产生的信号，本根开盘成交
        for sig in sorted(signals.get(t, []), key=lambda x: (-x["score"], x["symbol"])):
            sym = sig["symbol"]
            bar = bars.get(sym, {}).get(t)
            if not bar or sig["score"] < min_score or sym in opened:
                continue
            counts["signals"] += 1
            # v2.0.0-p7：回测跟模拟盘一致，不限制同时持仓数（同币仍不重复）；
            # 杠杆按评分目标（>=80 分 20x、70~80 分 10x），低于 70 分按风险预算。
            if live_rules and len(opened) >= MAX_POSITIONS:
                counts["rejected_risk"] += 1
                continue
            side, ref = sig["direction"], bar["open"]
            entry = ref * (1 + (slip if side == "LONG" else -slip))
            levels = risk_engine.atr_levels(side, entry, sig["atr"], sig["score"])
            today = _iso(t)[:10]
            state = risk_engine.account_state(capital, positions, [e for e in events if e["created_at"] >= today],
                                              datetime.fromtimestamp(t / 1000, timezone.utc))
            budget = levels["ok"] and risk_engine.risk_budget(state, side, sig["score"], sig["atr"] / entry * 100,
                                                              BASE_RISK, MAX_LEVERAGE, unlimited=not live_rules)
            if not budget or not budget["ok"]:
                counts["rejected_risk"] += 1
                continue
            size = size_position(entry, levels["stop"], budget["equity"], budget["risk_usdt"],
                                 budget["max_notional"], data[sym].get("rules"),
                                 target_leverage=None if live_rules else risk_engine.target_leverage(sig["score"]))
            if not size:
                counts["rejected_size"] += 1
                continue
            p = {"symbol": sym, "side": side, "entry": entry, "ref_entry": ref, "stop": levels["stop"],
                 "tp1": levels["tp1"], "tp2": levels["tp2"], "atr": sig["atr"], "quantity": size[0],
                 "tp1_qty": size[1], "remaining_qty": size[0], "tp1_done": False, "best": entry,
                 "status": "OPEN", "realized_pnl": 0.0, "fees_paid": 0.0, "funding_paid": 0.0,
                 "last_price": entry, "opened_at": _iso(t), "closed_at": None, "score": sig["score"],
                 "r": levels["stop_distance"]}  # 1R = 开仓止损距离，浮盈保护阶梯用（与模拟盘 r_distance 一致）
            positions.append(p)
            opened[sym] = p
        # 2) 用本根 K 线管理持仓
        for sym, p in list(opened.items()):
            bar = bars[sym].get(t)
            if not bar:
                continue
            long = p["side"] == "LONG"
            sgn = 1 if long else -1
            if (t in funding[sym] or t % H8 == 0) and p["opened_at"] < _iso(t):  # 跨过结算时刻（有的币 4h 结算）
                rate = funding[sym].get(t)
                counts["funding_charges"] += 1
                if rate is None:
                    counts["funding_assumed"] += 1
                    pay = bar["open"] * p["remaining_qty"] * ASSUMED_FUNDING
                else:
                    pay = bar["open"] * p["remaining_qty"] * rate * sgn
                p["fees_paid"] += pay
                p["funding_paid"] += pay
                totals["funding"] += pay
                # 借用平仓事件名，让资金费计入当日亏损限制
                events.append({"event": "STOP_LOSS", "created_at": _iso(t), "detail": {"gross_pnl": 0, "fee": pay}})
            hit_stop = bar["low"] <= p["stop"] if long else bar["high"] >= p["stop"]
            if hit_stop:
                gap = min(p["stop"], bar["open"]) if long else max(p["stop"], bar["open"])
                close(p, p["remaining_qty"], gap, t + H1, "TRAILING_STOP" if p["tp1_done"] else "STOP_LOSS")
                continue
            best = bar["high"] if long else bar["low"]
            if not p["tp1_done"] and (best >= p["tp1"] if long else best <= p["tp1"]):
                p["tp1_done"] = True
                close(p, min(p["tp1_qty"], p["remaining_qty"]), p["tp1"], t + H1, "TP1_HALF_CLOSE")
            if p["status"] == "OPEN" and (best >= p["tp2"] if long else best <= p["tp2"]):
                close(p, p["remaining_qty"], p["tp2"], t + H1, "TP2_FINAL_CLOSE")
            if p["status"] == "OPEN":
                p["last_price"] = bar["close"]
                # v2.0.0-p10：回测也跑浮盈保护阶梯（与模拟盘同一个 risk_engine.ladder_stop），
                # 按本根最高/最低价触发，新止损从下一根开始生效（止损优先，不偷看根内顺序）
                p["stop"], _ = risk_engine.ladder_stop(p["side"], p["entry"], p["stop"], bar["close"], p["r"], best=best)
                if p["tp1_done"]:
                    trail, p["best"] = risk_engine.trail_stop(p["side"], p["entry"], p["stop"],
                                                              p["best"], best, p["atr"])
                    p["stop"] = max(p["stop"], trail) if long else min(p["stop"], trail)
        curve.append(capital + sum(p["realized_pnl"] - p["fees_paid"] for p in positions)
                     + sum((p["last_price"] - p["entry"]) * p["remaining_qty"] * (1 if p["side"] == "LONG" else -1)
                           for p in opened.values()))

    for sym, p in list(opened.items()):
        close(p, p["remaining_qty"], p["last_price"], end, "END_OF_TEST")
    return _metrics(positions, curve, capital, totals, counts, start, end)


def _metrics(positions, curve, capital, totals, counts, start, end) -> dict[str, Any]:
    nets = [p["realized_pnl"] - p["fees_paid"] for p in positions]
    win, loss = sum(x for x in nets if x > 0), -sum(x for x in nets if x < 0)
    curve = curve + [capital + sum(nets)]
    peak, dd = capital, 0.0
    for v in curve:
        peak = max(peak, v)
        dd = max(dd, (peak - v) / peak * 100)
    reasons: dict[str, int] = {}
    for p in positions:
        reasons[p["exit_reason"]] = reasons.get(p["exit_reason"], 0) + 1
    return {"from": _iso(start)[:10], "to": _iso(end - 1)[:10], "trades": len(positions),
            "win_rate_pct": round(sum(x > 0 for x in nets) / len(nets) * 100, 2) if nets else 0.0,
            "net_pnl_usdt": round(sum(nets), 6), "return_pct": round(sum(nets) / capital * 100, 3),
            "profit_factor": round(win / loss, 3) if loss > 0 else (999.0 if win > 0 else 0.0),
            "max_drawdown_pct": round(dd, 3), "expectancy_usdt": round(sum(nets) / len(nets), 6) if nets else 0.0,
            "costs_usdt": {k: round(v, 6) for k, v in totals.items()}, "exit_reasons": reasons, **counts}


# ---------------------------------------------------------------- 样本外验证
def verdict(m: dict[str, Any]) -> dict[str, Any]:
    if m["trades"] < CRITERIA["min_trades"]:
        return {"result": "样本不足", "passed": False,
                "reasons": [f"样本外只有 {m['trades']} 笔，少于 {CRITERIA['min_trades']} 笔"]}
    bad = []
    if m["net_pnl_usdt"] <= 0:
        bad.append("扣除成本后不赚钱")
    if m["profit_factor"] < CRITERIA["min_profit_factor"]:
        bad.append(f"盈亏因子 {m['profit_factor']} < {CRITERIA['min_profit_factor']}")
    if m["max_drawdown_pct"] > CRITERIA["max_drawdown_pct"]:
        bad.append(f"最大回撤 {m['max_drawdown_pct']}% > {CRITERIA['max_drawdown_pct']}%")
    return {"result": "未通过" if bad else "通过", "passed": not bad, "reasons": bad}


def run(data: dict[str, dict], capital: float, split: float = 0.7,
        progress: Optional[Callable[[str], None]] = None, live_rules: bool = True) -> dict[str, Any]:
    """前 split 段调参，后段只验证一次；当前线上参数也单独报告。"""
    traded = [s for s, d in data.items() if d.get("trade", True)]
    starts = [d["h1"][99]["time"] + H1 for s, d in data.items() if s in traded and len(d["h1"]) > 100]
    if "BTCUSDT" not in data or not starts:
        return {"ok": False, "reason": "历史数据不足（每个币至少需要 100 根以上 1h K 线，且必须有 BTC）"}
    signals = build_signals(data, progress)
    first, last = min(starts), max(data[s]["h1"][-1]["time"] for s in traded) + H1
    # 4h 指标需要 55 根热身
    first = max(first, data["BTCUSDT"]["h4"][min(54, len(data["BTCUSDT"]["h4"]) - 1)]["time"] + H4)
    if last - first < 300 * H1:
        return {"ok": False, "reason": "热身后可回测区间不足 300 小时，请增加天数"}
    cut = first + int((last - first) * split) // H1 * H1
    live_score, live_atr = signal_engine.min_score(), risk_engine.config()["atr_stop_mult"]

    def sim(a: int, b: int, score: float, atr: float) -> dict[str, Any]:
        with risk_engine.override(atr_stop_mult=atr):
            return simulate(data, signals, a, b, capital, score, live_rules)

    if progress:
        progress("样本内调参")
    grid = [{"min_score": s, "atr_stop_mult": a, **sim(first, cut, s, a)} for s in GRID_SCORE for a in GRID_ATR]
    usable = [g for g in grid if g["trades"] >= CRITERIA["min_trades"]]
    best = max(usable, key=lambda g: g["net_pnl_usdt"] / capital * 100 / max(g["max_drawdown_pct"], 1.0)) if usable else None
    if progress:
        progress("样本外验证")
    current = {"min_score": live_score, "atr_stop_mult": live_atr,
               "in_sample": sim(first, cut, live_score, live_atr),
               "out_of_sample": sim(cut, last, live_score, live_atr)}
    current["verdict"] = verdict(current["out_of_sample"])
    control = None
    if live_rules:  # 对照组：同参数，按模拟盘 p7 规则（高分高杠杆、无上限）
        with risk_engine.override(atr_stop_mult=live_atr):
            control = {"rules": "模拟盘 p7：评分≥80 目标 20x、70~80 目标 10x、无上限",
                       "in_sample": simulate(data, signals, first, cut, capital, live_score),
                       "out_of_sample": simulate(data, signals, cut, last, capital, live_score)}
    tuned = None
    if best:
        tuned = {"min_score": best["min_score"], "atr_stop_mult": best["atr_stop_mult"],
                 "in_sample": sim(first, cut, best["min_score"], best["atr_stop_mult"]),
                 "out_of_sample": sim(cut, last, best["min_score"], best["atr_stop_mult"])}
        tuned["verdict"] = verdict(tuned["out_of_sample"])
    return {"ok": True, "engine": "v2.0-phase3", "generated_at": datetime.now(timezone.utc).isoformat(),
            "symbols": traded, "capital_usdt": capital, "split": split, "split_date": _iso(cut)[:10],
            "criteria": CRITERIA, "rules": "实盘规则（4% 风险预算、≤20x、≤5 仓、保留回撤/日亏/组合限制）" if live_rules else "模拟盘 p7 规则",
            "current_params": current, "tuned_params": tuned, "paper_rules_control": control,
            "tuned_note": None if best else "样本内没有任何参数组合达到最少交易数，未调参",
            "grid_in_sample": [{k: g[k] for k in ("min_score", "atr_stop_mult", "trades", "net_pnl_usdt",
                                                  "profit_factor", "max_drawdown_pct")} for g in grid],
            "limitations": [
                "回测把每个达标的 1h 收盘都当作信号；实际模拟盘只在本地工作台推送时开仓，结果不能直接对应",
                "没有历史 OI，评分按其余维度归一化，与实时评分有差异",
                "没有历史买卖价差，未做流动性过滤；币种是按现在挑的，存在幸存者偏差",
                "OKX 资金费率历史约 3 个月，更早时段按每 8h 0.01% 扣费",
                "1h K 线看不到根内走势顺序：止损优先，跟踪止损从下一根生效",
                "主结果按实盘规则；paper_rules_control 是模拟盘 p7 规则的对照，不要混着看"]}


# ---------------------------------------------------------------- 阶段 4：参数建议对照
PARAM_KEYS = {"SIGNAL_MIN_SCORE": "min_score", "ATR_STOP_MULT": "atr_stop_mult", "TRAIL_ATR_MULT": "trail_atr_mult",
              "LADDER_ON": "ladder_on", "LADDER_BE_R": "ladder_be_r", "LADDER_LOCK_R": "ladder_lock_r",
              "LADDER_LOCK_PROFIT_R": "ladder_lock_profit_r"}
_RISK_KEYS = ("atr_stop_mult", "trail_atr_mult", "ladder_on", "ladder_be_r", "ladder_lock_r", "ladder_lock_profit_r")


def compare(data: dict[str, dict], capital: float, param: str, suggested: float,
            progress: Optional[Callable[[str], None]] = None) -> dict[str, Any]:
    """同一段历史上只改一个参数，前后两半分别对照。两半都更好才算支持。"""
    key = PARAM_KEYS[param]
    traded = [s for s, d in data.items() if d.get("trade", True)]
    if "BTCUSDT" not in data or any(len(data[s]["h1"]) < 500 for s in traded):
        return {"ok": False, "reason": "历史数据不足"}
    signals = build_signals(data, progress)
    first = max(max(data[s]["h1"][99]["time"] + H1 for s in traded), data["BTCUSDT"]["h4"][54]["time"] + H4)
    last = max(data[s]["h1"][-1]["time"] for s in traded) + H1
    mid = (first + last) // 2 // H1 * H1
    cfg = risk_engine.config()
    base = {"min_score": signal_engine.min_score(), **{k: cfg[k] for k in _RISK_KEYS}}
    halves, better = [], []
    for a, b in ((first, mid), (mid, last)):
        res = {}
        for name, v in (("current", base), ("suggested", {**base, key: float(suggested)})):
            with risk_engine.override(**{k: v[k] for k in _RISK_KEYS}):
                res[name] = simulate(data, signals, a, b, capital, v["min_score"])
        halves.append(res)
        quality = lambda m: m["net_pnl_usdt"] / capital * 100 / max(m["max_drawdown_pct"], 1.0)
        better.append(quality(res["suggested"]) > quality(res["current"]))
    enough = all(h["suggested"]["trades"] >= CRITERIA["min_trades"] for h in halves)
    profitable = halves[1]["suggested"]["net_pnl_usdt"] > 0
    result = "样本不足" if not enough else "回测支持" if all(better) and profitable else "回测不支持"
    return {"ok": True, "param": param, "current": base[key], "suggested": float(suggested),
            "result": result, "halves": halves, "generated_at": datetime.now(timezone.utc).isoformat(),
            "note": "回测信号与工作台推送不同；同一段历史反复试参数会越来越不可信。不会自动应用。"}


def validate_live(symbols: list[str], days: int, capital: float, param: str, suggested: float,
                  progress: Optional[Callable[[str], None]] = None) -> dict[str, Any]:
    return compare(load_data(symbols, days, progress), capital, param, suggested, progress)


# ---------------------------------------------------------------- 诊断：评分有没有预测力、比随机入场好不好
import random as _random
import statistics as _st

FWD_HOURS = (4, 12, 24)


def _bucket(score: float) -> str:
    return "≥80" if score >= 80 else "70-80" if score >= 70 else "60-70" if score >= 60 else "<60"


def _span(data: dict[str, dict], split: float = 0.7) -> tuple[int, int]:
    traded = [s for s, d in data.items() if d.get("trade", True)]
    first = max(min(d["h1"][99]["time"] + H1 for s, d in data.items() if s in traded),
                data["BTCUSDT"]["h4"][54]["time"] + H4)
    return first, max(data[s]["h1"][-1]["time"] for s in traded) + H1


def forward_returns(data: dict[str, dict], signals: dict[int, list[dict]], flip: bool = False) -> dict[str, Any]:
    """只看信号后的价格，不带止损止盈：入场=下一根开盘，持有 N 小时，扣往返成本。
    同币在持有期内的后续信号跳过，避免重叠样本把 n 吹大。flip=True 取相反方向。"""
    cost = 2 * (risk_engine.FEE_PER_SIDE + risk_engine.config()["slippage_per_side"])
    bars = {s: {x["time"]: x for x in d["h1"]} for s, d in data.items() if d.get("trade", True)}
    out: dict[str, Any] = {}
    for h in FWD_HOURS:
        groups: dict[str, list[float]] = {}
        last: dict[str, int] = {}
        for t in sorted(signals):
            for sig in signals[t]:
                sym = sig["symbol"]
                b0, b1 = bars.get(sym, {}).get(t), bars.get(sym, {}).get(t + (h - 1) * H1)
                if not b0 or not b1 or t < last.get(sym, 0):
                    continue
                last[sym] = t + h * H1
                sgn = (1 if sig["direction"] == "LONG" else -1) * (-1 if flip else 1)
                r = (sgn * (b1["close"] / b0["open"] - 1) - cost) * 100
                for g in ("全部", _bucket(sig["score"])):
                    groups.setdefault(g, []).append(r)
        out[f"{h}h"] = {g: _fwd_stats(v) for g, v in sorted(groups.items())}
    return {"round_trip_cost_pct": round(cost * 100, 3), "by_horizon": out}


def _fwd_stats(v: list[float]) -> dict[str, Any]:
    n = len(v)
    mean = sum(v) / n
    se = _st.pstdev(v) / n ** 0.5 if n > 1 else None
    return {"n": n, "mean_pct": round(mean, 4), "hit_pct": round(sum(x > 0 for x in v) / n * 100, 1),
            "t_stat": round(mean / se, 2) if se else None}


def _flipped(signals: dict[int, list[dict]], rnd: Optional[_random.Random]) -> dict[int, list[dict]]:
    out = {}
    for t, sigs in signals.items():
        out[t] = [{**x, "direction": ("SHORT" if x["direction"] == "LONG" else "LONG")
                   if rnd is None or rnd.random() < 0.5 else x["direction"]} for x in sigs]
    return out


def diagnose(data: dict[str, dict], capital: float, seeds: int = 5,
             progress: Optional[Callable[[str], None]] = None) -> dict[str, Any]:
    """评分策略 vs 随机方向 vs 反向，同样的止损止盈、成本与实盘规则；另附无止损的信号后收益。"""
    if "BTCUSDT" not in data:
        return {"ok": False, "reason": "必须包含 BTC 数据"}
    signals = build_signals(data, progress)
    first, last = _span(data)
    score = signal_engine.min_score()
    if progress:
        progress("信号后收益")
    fwd = {"real": forward_returns(data, signals), "flipped": forward_returns(data, signals, flip=True)}

    def sim(sig):
        return simulate(data, sig, first, last, capital, score, live_rules=True)

    if progress:
        progress("真实信号")
    real = sim(signals)
    keys = ("trades", "return_pct", "profit_factor", "max_drawdown_pct", "win_rate_pct")
    pick = lambda m: {k: m[k] for k in keys}
    rand = []
    for i in range(seeds):
        if progress:
            progress(f"随机方向 {i + 1}/{seeds}")
        rand.append(pick(sim(_flipped(signals, _random.Random(i)))))
    if progress:
        progress("反向")
    flip = sim(_flipped(signals, None))
    rets, pfs = [x["return_pct"] for x in rand], [x["profit_factor"] for x in rand]
    f12 = fwd["real"]["by_horizon"]["12h"].get("全部")
    notes = []
    if real["return_pct"] > max(rets):
        notes.append("止损止盈交易：真实信号好于全部随机方向样本")
    elif real["return_pct"] < min(rets):
        notes.append("止损止盈交易：真实信号差于全部随机方向样本（入场方向可能没有预测力甚至偏反）")
    else:
        notes.append("止损止盈交易：真实信号落在随机方向的范围内，与随机入场无法区分")
    if f12 and f12["t_stat"] is not None:
        t = f12["t_stat"]
        notes.append(f"信号后 12 小时（扣成本）平均 {f12['mean_pct']}%，t={t}："
                     + ("统计上显著为正" if t >= 2 else "统计上显著为负" if t <= -2 else "无显著预测力"))
    if flip["return_pct"] > real["return_pct"]:
        notes.append("反向做法比正向更好：不能直接当作策略，但说明当前方向判断没有优势")
    return {"ok": True, "engine": "v2.0-diagnose", "generated_at": datetime.now(timezone.utc).isoformat(),
            "capital_usdt": capital, "from": _iso(first)[:10], "to": _iso(last - 1)[:10],
            "real": pick(real), "random": {"runs": rand, "return_range_pct": [min(rets), max(rets)],
                                           "pf_range": [min(pfs), max(pfs)]},
            "flipped": pick(flip), "forward": fwd, "conclusions": notes,
            "limitations": ["全周期一次性对照，不调参，不分样本内外",
                            "信号后收益做了同币持有期去重；随机方向只翻转方向，信号时刻与止损距离不变",
                            "回测没有历史 OI 与流动性过滤；不能解释为实盘表现"]}


def diagnose_live(symbols: list[str], days: int, capital: float,
                  progress: Optional[Callable[[str], None]] = None) -> dict[str, Any]:
    return diagnose(load_data(symbols, days, progress), capital, progress=progress)


# ---------------------------------------------------------------- 拉数据
def load_data(symbols: list[str], days: int, progress: Optional[Callable[[str], None]] = None) -> dict[str, dict]:
    start = int(time.time() * 1000) - days * 24 * H1
    symbols = [market_router.normalize_symbol(s) for s in symbols]
    wanted = list(dict.fromkeys(symbols + ["BTCUSDT"]))
    data = {}
    for s in wanted:
        if progress:
            progress(f"下载 {s}")
        data[s] = {"h1": market_router.get_history_candles(s, "1h", start - 100 * H1),
                   "h4": market_router.get_history_candles(s, "4h", start - 100 * H4),
                   "funding": market_router.get_funding_history(s, start),
                   "rules": market_router.instrument_size_rules(s), "trade": s in symbols}
    return data


def run_live(symbols: list[str], days: int, capital: float,
             progress: Optional[Callable[[str], None]] = None) -> dict[str, Any]:
    return {**run(load_data(symbols, days, progress), capital, progress=progress), "days": days}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="NEXUS QUANT 阶段 3 回测")
    ap.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    ap.add_argument("--days", type=int, default=180)
    ap.add_argument("--capital", type=float, default=15.0)
    ap.add_argument("--out", default="backtest_report.json")
    a = ap.parse_args()
    report = run_live(a.symbols.split(","), a.days, a.capital, progress=lambda m: print(m, flush=True))
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(json.dumps(report.get("current_params", report), ensure_ascii=False, indent=2))
