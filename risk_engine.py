"""NEXUS QUANT v2.0 阶段 2：风险管理（纯计算，不联网，不下单，不写库）。

原则：单笔 4% 是实盘上限，实盘路径只会缩小仓位，永远不会放大。
模拟盘（v2.0.0-p7 起）不设仓位/杠杆上限：高分信号按目标杠杆（≥80 分
20x、70~80 分 10x）直接定名义价值，单笔风险 = 目标杠杆 × 止损距离。

动态仓位   实际风险 = 权益 × 4% × 评分系数 × 波动系数 × 回撤系数 × 连亏系数
组合限制   全部持仓风险 / 同方向风险 / 组合名义价值 / 当日亏损 / 总回撤
ATR 止损   止损距离 = max(ATR × 倍数, 价格 × 最小距离)，超过最大距离则拒绝
动态止盈   TP1 = 1R 平半仓 → 止损移到保本 → 余仓按 ATR 跟踪；TP2 按评分取 2R~3R
浮盈保护   v2.0.0-p9 阶梯：浮盈到 0.5R 止损移到保本，浮盈到 1R 锁定 +0.5R，
           之后与 TP1 后的 ATR 跟踪取更有利者；TP1 之前也跑，不依赖 tp1_done。
"""
from __future__ import annotations

import math
import os
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Optional

FEE_PER_SIDE = 0.0005
CLOSE_EVENTS = ("STOP_LOSS", "TRAILING_STOP", "TP1_HALF_CLOSE", "TP2_FINAL_CLOSE", "EMERGENCY_CLOSE")


def _env(name: str, default: float, lo: float, hi: float) -> float:
    """读环境变量；非数字、非有限值或超出范围一律用默认值。"""
    try:
        v = float(os.environ.get(name, ""))
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) and lo <= v <= hi else default


def enabled() -> bool:
    return os.environ.get("RISK_V2", "true").strip().lower() in ("1", "true", "yes", "on")


_OVERRIDE: ContextVar[dict] = ContextVar("risk_override", default={})


@contextmanager
def override(**values: float):
    """仅当前线程临时改参数（回测调参用），不影响同进程里正在运行的模拟盘。"""
    token = _OVERRIDE.set({**_OVERRIDE.get(), **values})
    try:
        yield
    finally:
        _OVERRIDE.reset(token)


def config() -> dict[str, float]:
    base = {
        "atr_stop_mult": _env("ATR_STOP_MULT", 2.0, 0.5, 10),
        "min_stop_pct": _env("MIN_STOP_PCT", 0.4, 0.2, 10),
        "max_stop_pct": _env("MAX_STOP_PCT", 8.0, 0.5, 30),
        "trail_atr_mult": _env("TRAIL_ATR_MULT", 2.0, 0.5, 10),
        "slippage_per_side": _env("SLIPPAGE_PER_SIDE", 0.0002, 0, 0.01),
        "max_portfolio_risk_pct": _env("PORTFOLIO_MAX_RISK_PCT", 12.0, 0, 100),
        "max_side_risk_pct": _env("SAME_SIDE_MAX_RISK_PCT", 8.0, 0, 100),
        "max_daily_loss_pct": _env("DAILY_MAX_LOSS_PCT", 8.0, 0, 100),
        "drawdown_reduce_pct": _env("DRAWDOWN_REDUCE_PCT", 10.0, 0, 100),
        "drawdown_halt_pct": _env("DRAWDOWN_HALT_PCT", 20.0, 0, 100),
    }
    return {**base, **_OVERRIDE.get()}


def cost_rate() -> float:
    """单边成本（手续费 + 滑点估计）。"""
    return FEE_PER_SIDE + config()["slippage_per_side"]


# ---------------------------------------------------------------- 止损止盈
def tp2_multiple(score: Optional[float]) -> float:
    if score is None or score < 70:
        return 2.0
    return 3.0 if score >= 80 else 2.5


def target_leverage(score: Optional[float]) -> Optional[float]:
    """v2.0.0-p7 模拟盘杠杆目标：看准了直接上杠杆，不按风险预算反推。

    评分 ≥80 → 目标 20x；70~80 → 目标 10x；低于 70 或无评分 → None，
    走原来的风险预算 sizing（杠杆只是算出来的倍数）。只用于模拟盘；
    实盘仍按风险预算算仓、杠杆上限 20x。注意：目标杠杆下的单笔风险 =
    目标杠杆 × 止损距离（例如 20x 配 1% 止损，一笔亏掉本金的 20%）。
    """
    if score is None or score < 70:
        return None
    return 20.0 if score >= 80 else 10.0


def atr_levels(direction: str, entry: float, atr: Optional[float],
               score: Optional[float]) -> dict[str, Any]:
    c = config()
    if not atr or not math.isfinite(atr) or atr <= 0 or entry <= 0:
        return {"ok": False, "reason": "ATR 不可用，保守不开单"}
    dist = max(atr * c["atr_stop_mult"], entry * c["min_stop_pct"] / 100)
    if dist > entry * c["max_stop_pct"] / 100:
        return {"ok": False, "reason": f"ATR 止损距离 {dist / entry:.2%} 超过上限 {c['max_stop_pct']:g}%，波动过大"}
    sgn = 1 if direction == "LONG" else -1
    mult = tp2_multiple(score)
    stop, tp1, tp2 = entry - sgn * dist, entry + sgn * dist, entry + sgn * dist * mult
    if min(stop, tp1, tp2) <= 0:
        return {"ok": False, "reason": "按 ATR 算出的价位无效"}
    return {"ok": True, "stop": stop, "tp1": tp1, "tp2": tp2, "atr": atr,
            "reward_risk": mult, "stop_distance": dist}


def trail_stop(side: str, entry: float, stop: float, best: float, price: float,
               atr: float) -> tuple[float, float]:
    """TP1 之后调用。返回 (新止损, 新最优价)。止损只朝有利方向移动。"""
    k, cost = config()["trail_atr_mult"], cost_rate()
    if side == "LONG":
        best = max(best, price)
        return max(stop, entry * (1 + cost) / (1 - cost), best - k * atr), best
    best = min(best, price)
    return min(stop, entry * (1 - cost) / (1 + cost), best + k * atr), best


def ladder_stop(side: str, entry: float, stop: float, price: float,
                r: float) -> tuple[float, Optional[float]]:
    """v2.0.0-p9 浮盈保护阶梯。返回 (阶梯止损价, 触发档位或 None)。

    f = 浮盈 / 1R（R 为开仓止损距离）。f >= 0.5 → 保本（含成本）；
    f >= 1.0 → 锁定 +0.5R（不低于保本价）。止损只朝有利方向移动；
    不到 0.5R 返回原止损。TP1 之前也跑，不依赖 tp1_done / risk_model，
    所以 v1.9.5 时开的老仓（没有 risk_model）同样受保护。
    阈值带 1e-9 容差：tp1-entry 的浮点结果可能比存的 R 小约 1e-15，
    不加容差会在恰好 1R 处掉进 0.5 档（v1.9.3 修 RR 的同类问题）。
    """
    if not r or not math.isfinite(r) or r <= 0 or entry <= 0:
        return stop, None
    cost = cost_rate()
    if side == "LONG":
        f = (price - entry) / r
        be = entry * (1 + cost) / (1 - cost)
        if f >= 1.0 - 1e-9:
            return max(stop, be, entry + 0.5 * r), 1.0
        if f >= 0.5 - 1e-9:
            return max(stop, be), 0.5
        return stop, None
    f = (entry - price) / r
    be = entry * (1 - cost) / (1 + cost)
    if f >= 1.0 - 1e-9:
        return min(stop, be, entry - 0.5 * r), 1.0
    if f >= 0.5 - 1e-9:
        return min(stop, be), 0.5
    return stop, None


# ---------------------------------------------------------------- 账户状态
def position_risk(pos: dict[str, Any]) -> float:
    """按当前止损价，剩余仓位最多还会亏多少（含往返成本）。止损已锁盈则为 0。"""
    sgn = 1 if pos["side"] == "LONG" else -1
    entry, stop, qty = float(pos["entry"]), float(pos["stop"]), float(pos["remaining_qty"])
    loss = (entry - stop) * sgn * qty + (entry + stop) * qty * cost_rate()
    return max(0.0, loss)


def account_state(capital: float, positions: list[dict[str, Any]],
                  events: list[dict[str, Any]], now: Optional[datetime] = None) -> dict[str, Any]:
    """positions：全部模拟仓；events：[{event, detail(dict), created_at(ISO)}]。"""
    now = now or datetime.now(timezone.utc)
    net = lambda p: float(p.get("realized_pnl") or 0) - float(p.get("fees_paid") or 0)
    opened = [p for p in positions if p["status"] == "OPEN"]
    closed = sorted((p for p in positions if p["status"] == "CLOSED"),
                    key=lambda p: p.get("closed_at") or "")
    realized = sum(net(p) for p in positions)
    unrealized = sum((float(p.get("last_price") or p["entry"]) - float(p["entry"]))
                     * float(p["remaining_qty"]) * (1 if p["side"] == "LONG" else -1) for p in opened)
    running = peak = capital
    for p in closed:
        running += net(p)
        peak = max(peak, running)
    current = capital + realized + unrealized
    drawdown = max(0.0, (peak - current) / peak * 100) if peak > 0 else 100.0
    streak = 0
    for p in reversed(closed):
        if net(p) >= 0:
            break
        streak += 1
    today = now.strftime("%Y-%m-%d")  # UTC 日（北京时间 08:00 换日）
    day_pnl = sum(float(e["detail"].get("gross_pnl") or 0) - float(e["detail"].get("fee") or 0)
                  for e in events
                  if e["event"] in CLOSE_EVENTS and str(e["created_at"]).startswith(today))
    return {
        # 亏损会缩小下单本金；盈利不会超过人工授权的 AI 资金上限
        "equity": max(0.0, capital + min(0.0, realized + min(0.0, unrealized))),
        "capital": capital,
        "drawdown_pct": drawdown,
        "losing_streak": streak,
        "day_pnl": day_pnl,
        "open_risk": sum(position_risk(p) for p in opened),
        "open_risk_long": sum(position_risk(p) for p in opened if p["side"] == "LONG"),
        "open_risk_short": sum(position_risk(p) for p in opened if p["side"] == "SHORT"),
        "open_notional": sum(float(p["entry"]) * float(p["remaining_qty"]) for p in opened),
        "open_count": len(opened),
    }


# ---------------------------------------------------------------- 动态仓位 + 组合限制
def risk_budget(state: dict[str, Any], direction: str, score: Optional[float],
                atr_pct: Optional[float], base_risk: float, max_leverage: float,
                unlimited: bool = False) -> dict[str, Any]:
    """unlimited=True（v2.0.0-p7 模拟盘）：不设仓位/杠杆上限——跳过回撤停止线、
    当日亏损停止线、组合总风险/同方向风险上限、组合名义价值上限。单笔风险
    预算（4% × 评分/波动/回撤/连亏系数）照常算，杠杆目标另由 target_leverage
    决定。实盘一律 unlimited=False，走原来的全部限制。"""
    c = config()
    equity = state["equity"]
    if equity <= 0:
        return {"ok": False, "reason": "模拟权益已为 0，停止开仓"}
    if not unlimited and state["drawdown_pct"] >= c["drawdown_halt_pct"]:
        return {"ok": False, "reason": f"总回撤 {state['drawdown_pct']:.1f}% 达到停止线 {c['drawdown_halt_pct']:g}%"}
    day_limit = state["capital"] * c["max_daily_loss_pct"] / 100
    if not unlimited and -state["day_pnl"] >= day_limit:
        return {"ok": False, "reason": f"当日亏损 {-state['day_pnl']:.4f} USDT 达到上限 {day_limit:.4f}，今日停止开仓"}

    factors = {
        "score": 1.0 if score is not None and score >= 80 else 0.75 if score is not None and score >= 70 else 0.5,
        "volatility": 0.5 if atr_pct is None or atr_pct > 4 else 0.75 if atr_pct > 2 else 1.0,
        "drawdown": 0.5 if state["drawdown_pct"] >= c["drawdown_reduce_pct"] else 1.0,
        "losing_streak": 0.5 if state["losing_streak"] >= 3 else 1.0,
    }
    wanted = equity * base_risk * math.prod(factors.values())
    if unlimited:
        return {"ok": True, "risk_usdt": wanted, "equity": equity, "factors": factors,
                "capped_by_portfolio": False, "max_notional": float("inf")}
    side_open = state["open_risk_long" if direction == "LONG" else "open_risk_short"]
    room_total = equity * c["max_portfolio_risk_pct"] / 100 - state["open_risk"]
    room_side = equity * c["max_side_risk_pct"] / 100 - side_open
    if room_total <= 1e-9:
        return {"ok": False, "reason": f"组合总风险已达上限 {c['max_portfolio_risk_pct']:g}%"}
    if room_side <= 1e-9:
        return {"ok": False, "reason": f"同方向（{direction}）风险已达上限 {c['max_side_risk_pct']:g}%"}
    room_notional = equity * max_leverage - state["open_notional"]
    if room_notional <= 0:
        return {"ok": False, "reason": f"组合名义价值已达权益的 {max_leverage:g} 倍"}
    risk = min(wanted, room_total, room_side)
    return {"ok": True, "risk_usdt": risk, "equity": equity, "factors": factors,
            "capped_by_portfolio": risk < wanted - 1e-12, "max_notional": room_notional}
