"""NEXUS QUANT v2.0 阶段 5/6：策略竞争统计、自动淘汰、晋级门槛（纯计算，不联网、不下单、不写库）。

状态（存库，见 main.py）：
  ACTIVE          模拟盘正常跑，可以开新仓
  PAUSED          被自动淘汰规则或人工暂停；不再开新仓（已有持仓照常管理）；只能人工恢复
  LIVE_CANDIDATE  满足全部门槛并经人工批准；只是“候选”，不会自己开实盘

晋级门槛（全部满足才允许人工批准，批准时服务端会重新核对，不能绕过）：
  1 策略完成历史回测            2 样本外验证通过
  3 模拟交易 ≥ 100 笔           4 扣手续费和滑点后 Profit Factor ≥ 1.30
  5 最大回撤 ≤ 12%              6 人工批准

这些是最低验收线，不是盈利保证。100 笔的统计置信度其实不高，下面会把平均 R 的 95% 下界
单独列出来（只展示，不当门槛），避免把“运气好”当成“有优势”。
"""
from __future__ import annotations

import math
import os
from typing import Any, Optional

LEGACY = "workbench"  # 升级前开的仓、以及本地工作台 webhook 推送的信号
LAB = ["trend_breakout", "pullback_confirm", "momentum", "range_reversal"]
ALL = [LEGACY] + LAB
ACTIVE, PAUSED, CANDIDATE = "ACTIVE", "PAUSED", "LIVE_CANDIDATE"


def _env(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, ""))
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def criteria() -> dict[str, float]:
    return {"min_trades": _env("PROMOTE_MIN_TRADES", 100), "min_profit_factor": _env("PROMOTE_MIN_PF", 1.30),
            "max_drawdown_pct": _env("PROMOTE_MAX_DD_PCT", 12.0)}


def pause_rules() -> dict[str, float]:
    return {"loss_streak": _env("PAUSE_LOSS_STREAK", 6), "window": _env("PAUSE_WINDOW", 20),
            "window_pf": _env("PAUSE_WINDOW_PF", 0.8), "max_drawdown_pct": _env("PAUSE_MAX_DD_PCT", 12.0)}


def thin_multiplier(liq: Any, live_min: Optional[float]) -> float:
    """薄币滑点倍数（p18）：24h 成交额低于实盘档门槛时，滑点按 实盘门槛/成交额 放大，最多 4 倍。
    未知成交额（升级前的旧单）按 1 倍，不惩罚。"""
    try:
        liq = float(liq)
    except (TypeError, ValueError):
        return 1.0
    if not live_min or liq <= 0 or liq >= live_min:
        return 1.0
    return min(4.0, live_min / liq)


def liquid_only(trades: list[dict[str, Any]], live_min: Optional[float]) -> list[dict[str, Any]]:
    """只留“实盘会交易的流动性档”以内的交易（成交额未知的旧单保留）。晋级证据只能来自这部分：
    模拟环境放宽流动性是为了多攒样本，但在薄币上赚的钱，不能当成“实盘也能赚”的证据。"""
    if not live_min:
        return list(trades)
    out = []
    for t in trades:
        try:
            liq = float(t["liq_24h"]) if t.get("liq_24h") is not None else None
        except (TypeError, ValueError):
            liq = None
        if liq is None or liq >= live_min:
            out.append(t)
    return out


def adjusted_net(t: dict[str, Any], slippage_per_side: float, live_min: Optional[float] = None) -> float:
    """已扣手续费的净盈亏，再扣估计滑点（模拟成交价本身不含滑点；薄币按 thin_multiplier 放大）。"""
    slip = slippage_per_side * thin_multiplier(t.get("liq_24h"), live_min)
    return float(t["net"]) - 2 * slip * float(t.get("notional") or 0)


def stats(trades: list[dict[str, Any]], capital: float, slippage_per_side: float = 0.0,
          live_min: Optional[float] = None) -> dict[str, Any]:
    rows = sorted(trades, key=lambda t: str(t.get("closed_at") or ""))
    nets = [adjusted_net(t, slippage_per_side, live_min) for t in rows]
    n = len(rows)
    win, loss = sum(x for x in nets if x > 0), -sum(x for x in nets if x < 0)
    eq = peak = capital
    dd = 0.0
    for x in nets:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, (peak - eq) / peak * 100 if peak > 0 else 100.0)
    streak = 0
    for x in reversed(nets):
        if x >= 0:
            break
        streak += 1
    rs = [float(t["r"]) for t in rows]
    mean = sum(rs) / n if n else 0.0
    sd = (sum((v - mean) ** 2 for v in rs) / (n - 1)) ** 0.5 if n > 1 else 0.0
    return {"trades": n,
            "win_rate_pct": round(sum(x > 0 for x in nets) / n * 100, 1) if n else 0.0,
            "profit_factor": round(win / loss, 3) if loss > 0 else (999.0 if win > 0 else 0.0),
            "net_usdt": round(sum(nets), 6), "max_drawdown_pct": round(dd, 3),
            "avg_r": round(mean, 3), "avg_r_lower95": round(mean - 1.96 * sd / math.sqrt(n), 3) if n > 1 else None,
            "loss_streak": streak}


def pause_reason(trades: list[dict[str, Any]], capital: float, slippage_per_side: float = 0.0,
                 live_min: Optional[float] = None) -> Optional[str]:
    """自动淘汰：连续亏损、最近一段表现明显差、或回撤超限。样本太少不判。"""
    r = pause_rules()
    s = stats(trades, capital, slippage_per_side, live_min)
    if s["loss_streak"] >= r["loss_streak"]:
        return f"连续亏损 {s['loss_streak']} 笔（线 {r['loss_streak']:g}）"
    if s["max_drawdown_pct"] > r["max_drawdown_pct"]:
        return f"回撤 {s['max_drawdown_pct']}% 超过 {r['max_drawdown_pct']:g}%"
    w = int(r["window"])
    if s["trades"] >= w:
        rs = stats(sorted(trades, key=lambda t: str(t.get("closed_at") or ""))[-w:], capital, slippage_per_side, live_min)
        if rs["profit_factor"] < r["window_pf"]:
            return f"最近 {w} 笔 Profit Factor {rs['profit_factor']} 低于 {r['window_pf']:g}"
    return None


def promotion_checks(s: dict[str, Any], backtest: Optional[dict[str, Any]], status: str) -> dict[str, Any]:
    """backtest: {"passed": bool, "result": str, "generated_at": str} 或 None（没跑过）。"""
    c = criteria()
    checks = [
        {"name": "完成历史回测", "ok": backtest is not None,
         "detail": (backtest or {}).get("generated_at") or "还没有回测报告"},
        {"name": "样本外验证通过", "ok": bool(backtest and backtest.get("passed")),
         "detail": (backtest or {}).get("result") or "-"},
        {"name": f"模拟交易 ≥ {c['min_trades']:g} 笔", "ok": s["trades"] >= c["min_trades"],
         "detail": f"{s['trades']} 笔"},
        {"name": f"扣费扣滑点后 PF ≥ {c['min_profit_factor']:g}", "ok": s["trades"] > 0 and s["profit_factor"] >= c["min_profit_factor"],
         "detail": str(s["profit_factor"])},
        {"name": f"最大回撤 ≤ {c['max_drawdown_pct']:g}%", "ok": s["trades"] > 0 and s["max_drawdown_pct"] <= c["max_drawdown_pct"],
         "detail": f"{s['max_drawdown_pct']}%"},
        {"name": "没有被暂停", "ok": status != PAUSED, "detail": status},
    ]
    return {"checks": checks, "eligible": all(x["ok"] for x in checks),
            "passed": sum(x["ok"] for x in checks), "total": len(checks)}


def priority(trade_counts: dict[str, int], signals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """多个策略抢同样的仓位时，已平仓笔数少的优先（让样本少的策略也有机会积累），再按名称稳定排序。"""
    return sorted(signals, key=lambda s: (trade_counts.get(s["strategy"], 0), s["strategy"], s["symbol"]))
