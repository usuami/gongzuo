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
# v2.0.0-p14：逐仓强平默认维持保证金率（OKX BTC/ETH 等主流合约约 0.4%~0.5%，
# 小币更高；这里取 0.5% 近似，单测可覆盖不同 mmr）。
DEFAULT_MMR = 0.005
CLOSE_EVENTS = ("STOP_LOSS", "TRAILING_STOP", "TP1_HALF_CLOSE", "TP2_FINAL_CLOSE", "EMERGENCY_CLOSE", "LIQUIDATED")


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
        # v2.0.0-p10：浮盈保护阶梯参数化（默认值 = p9 的 0.5R 保本 / 1R 锁 +0.5R），可关闭、可回测对照
        "ladder_on": _env("LADDER_ON", 1.0, 0, 1),
        "ladder_be_r": _env("LADDER_BE_R", 0.5, 0.2, 2.0),
        "ladder_lock_r": _env("LADDER_LOCK_R", 1.0, 0.3, 3.0),
        "ladder_lock_profit_r": _env("LADDER_LOCK_PROFIT_R", 0.5, 0.1, 2.0),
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
    """v2.0.0-p22 纸面杠杆按评分（把握）分档，激进档。

    用户 2026-12-11 决定（取代 p20 固定 20x）：有把握杠杆不限、没把握
    少点。档位：≥85→50x、75~85→30x、65~75→20x、<65 或无评分→10x。
    实验室信号固定 70 分，落在 20x 档。定仓按可用保证金锁仓，杠杆只
    放大名义价值与盈亏、缩短强平距离（50x 约 1.5%、30x 约 2.8%、
    20x 约 4.5%、10x 约 9.5%）：高倍档止损宽于强平距离时先强平、
    亏光锁定保证金。名义另受可用保证金上限约束（main._risk_v2_preview），
    保证金门保留。只用于纸面；模拟盘/实盘仍按风险预算算仓、杠杆上限 20x。
    注：2026-12-09 入场诊断显示高分档后续表现并不更好，评分未证明能
    代表把握，此分档为用户决定的纸面实验。
    """
    if score is None:
        return 10.0
    if score >= 85:
        return 50.0
    if score >= 75:
        return 30.0
    if score >= 65:
        return 20.0
    return 10.0


# v2.0.0-p23：纸面单笔止损金额上限（占当前纸面权益比例）。
# p22 分档定仓只锁保证金、不管止损金额：低分档（10x）遇宽止损时，
# 一单止损可吃掉大半权益（2026-12-11 STRK 单：止损距离 7.5%，
# 名义 97.08U，打到止损亏约 7.31U、占当时权益约 79%）。用户
# 2026-12-11 决定给新单加单笔止损上限，超过就自动缩仓；杠杆档位
# 不变，现有持仓不动，只用于纸面（模拟盘/实盘定仓不走这里）。
STOP_RISK_CAP_PCT_OF_EQUITY = 0.30


def stop_risk_cap_notional(equity: float, entry: float,
                           stop_distance: float) -> Optional[float]:
    """名义上限：打到止损的亏损（含单边成本估计）不超过权益的
    STOP_RISK_CAP_PCT_OF_EQUITY。equity/entry/stop_distance 无效时
    返回 None（调用方不加此上限，沿用原有定仓与风控门）。"""
    if not equity or equity <= 0 or entry <= 0 or stop_distance <= 0:
        return None
    loss_frac = stop_distance / entry + cost_rate()
    if loss_frac <= 0:
        return None
    return STOP_RISK_CAP_PCT_OF_EQUITY * equity / loss_frac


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
                r: float, best: Optional[float] = None) -> tuple[float, Optional[float]]:
    """浮盈保护阶梯（p9 引入，p10 改为按“最高浮盈”触发并参数化）。返回 (阶梯止损价, 触发档位或 None)。

    f = 最大浮盈 / 1R（R 为开仓止损距离）。最大浮盈取 price 与 best（持仓期间见过的最有利价，
    LONG 为最高价、SHORT 为最低价，来自 1m K 线的影线）里更有利的那个：引擎每 60 秒才取一次价，
    影线冲到 1R 又掉回来，用现价算 f 会漏掉这一档。
    f >= ladder_be_r（默认 0.5）→ 保本（含成本）；f >= ladder_lock_r（默认 1.0）→ 锁定
    ladder_lock_profit_r（默认 +0.5R，且不低于保本价）。止损只朝有利方向移动；
    LADDER_ON=0 时不动。TP1 之前也跑，不依赖 tp1_done / risk_model，老仓同样受保护。
    阈值带 1e-9 容差：tp1-entry 的浮点结果可能比存的 R 小约 1e-15（同 v1.9.3 修 RR 的问题）。
    """
    c = config()
    if c["ladder_on"] < 0.5 or not r or not math.isfinite(r) or r <= 0 or entry <= 0:
        return stop, None
    be_r, lock_r = c["ladder_be_r"], c["ladder_lock_r"]
    lock_p = min(c["ladder_lock_profit_r"], lock_r * 0.9)  # 锁盈位必须明显低于触发位，否则一触发就被打掉
    cost = cost_rate()
    if side == "LONG":
        f = (max(price, best if best is not None else price) - entry) / r
        be = entry * (1 + cost) / (1 - cost)
        if f >= lock_r - 1e-9:
            return max(stop, be, entry + lock_p * r), lock_r
        if f >= be_r - 1e-9:
            return max(stop, be), be_r
        return stop, None
    f = (entry - min(price, best if best is not None else price)) / r
    be = entry * (1 - cost) / (1 + cost)
    if f >= lock_r - 1e-9:
        return min(stop, be, entry - lock_p * r), lock_r
    if f >= be_r - 1e-9:
        return min(stop, be), be_r
    return stop, None


def liquidation_price(side: str, entry: float, qty: float, margin: float,
                      mmr: float = DEFAULT_MMR) -> Optional[float]:
    """v2.0.0-p14：逐仓强平价。仓位权益 = 保证金 + 未实现盈亏；强平发生在
    仓位权益 = 维持保证金（mmr × 标记价 × 数量）那一刻。

    LONG:  liq = (entry×qty − margin) / (qty × (1 − mmr))
    SHORT: liq = (entry×qty + margin) / (qty × (1 + mmr))
    margin ≤ 0、入场/数量无效，或算出来 liq ≤ 0（保证金 ≥ 名义，即杠杆 ≤1，
    价格跌到 0 都不会爆仓）时返回 None。
    """
    if (not all(math.isfinite(v) for v in (entry, qty, margin, mmr))
            or entry <= 0 or qty <= 0 or margin <= 0 or mmr < 0):
        return None
    if side == "LONG":
        liq = (entry * qty - margin) / (qty * (1 - mmr))
    elif side == "SHORT":
        liq = (entry * qty + margin) / (qty * (1 + mmr))
    else:
        return None
    if not math.isfinite(liq) or liq <= 0:
        return None
    return liq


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
