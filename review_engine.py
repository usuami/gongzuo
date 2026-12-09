"""NEXUS QUANT v2.0 阶段 4：模拟盘复盘（纯计算，不联网、不下单、不改任何参数）。

这是基于规则和统计的复盘，不是大模型，也不会自己“训练”出新策略。
样本不足时只列数字，不下结论；建议必须先过回测对照，再由人手动改环境变量。
R = 单笔净盈亏 / 开仓时的风险预算。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

MIN_TRADES = 20       # 少于这个数不提任何建议
MIN_SEGMENT = 8       # 分组少于这个数不判为弱点
TUNABLE = {"SIGNAL_MIN_SCORE": (60.0, 85.0), "ATR_STOP_MULT": (1.0, 3.5), "TRAIL_ATR_MULT": (1.0, 3.5)}
# v2.0.0-p10：阶梯参数只开放“回测对照”（/review/validate），不进自动建议（review() 只给上面三个参数提建议）
LADDER_VALIDATE = {"LADDER_ON": (0.0, 1.0), "LADDER_BE_R": (0.2, 2.0), "LADDER_LOCK_R": (0.3, 3.0),
                   "LADDER_LOCK_PROFIT_R": (0.1, 2.0)}


def _hours(a: Optional[str], b: Optional[str]) -> Optional[float]:
    try:
        return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 3600
    except (TypeError, ValueError):
        return None


def trade_record(pos: dict[str, Any], preview: dict[str, Any], signal: dict[str, Any]) -> Optional[dict[str, Any]]:
    """把一笔已平仓的模拟仓整理成复盘记录；缺风险预算的返回 None。"""
    risk = float(preview.get("risk_usdt") or 0)
    if risk <= 0:
        return None
    gross = float(pos.get("realized_pnl") or 0)
    net = gross - float(pos.get("fees_paid") or 0)
    long = pos["side"] == "LONG"
    entry = float(pos["entry"])
    dist = abs(entry - float(preview.get("initial_stop") or preview.get("stop") or pos["stop"]))
    mfe = mae = None
    hi, lo = preview.get("seen_high"), preview.get("seen_low")
    if dist > 0 and hi is not None and lo is not None:
        mfe = max(0.0, (hi - entry) if long else (entry - lo)) / dist
        mae = max(0.0, (entry - lo) if long else (hi - entry)) / dist
    hours = _hours(pos.get("opened_at"), pos.get("closed_at"))
    tp1 = bool(pos.get("tp1_done"))
    tags = []
    if net < 0:
        if gross > 0:
            tags.append("成本吃掉利润")
        if mfe is not None and mfe < 0.3:
            tags.append("开仓即走反")
        if mfe is not None and mfe >= 0.7 and not tp1:
            tags.append("浮盈回吐到止损")
        if not tp1 and hours is not None and hours <= 2:
            tags.append("两小时内被止损")
    comps = signal.get("score_components") or {}
    weak = [k for k, v in comps.items()
            if v.get("available") and v.get("max") and v["points"] / v["max"] < 0.5]
    return {"signal_id": pos["signal_id"], "symbol": pos["symbol"], "side": pos["side"],
            "net": net, "r": net / risk, "score": signal.get("signal_score"), "tp1": tp1,
            "hours": hours, "mfe_r": mfe, "mae_r": mae, "tags": tags, "weak_dims": weak,
            "params": preview.get("params"), "closed_at": pos.get("closed_at"),
            # 阶段 5：策略归属（升级前或工作台推送的信号没有该字段，归为 workbench）和名义价值（估滑点用）
            "strategy": signal.get("strategy") or "workbench",
            # p18：开仓时该币的 24h 成交额（没有就是 None）。晋级只认实盘流动性档以内的交易，薄币扣更多滑点
            "liq_24h": signal.get("liq_24h"),
            "notional": entry * float(pos.get("quantity") or 0)}


def stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    win = sum(x["r"] for x in rows if x["r"] > 0)
    loss = -sum(x["r"] for x in rows if x["r"] < 0)
    return {"trades": n, "win_rate_pct": round(sum(x["r"] > 0 for x in rows) / n * 100, 1) if n else 0.0,
            "avg_r": round(sum(x["r"] for x in rows) / n, 3) if n else 0.0,
            "profit_factor": round(win / loss, 3) if loss else (999.0 if win else 0.0),
            "net_usdt": round(sum(x["net"] for x in rows), 6)}


def _score_bucket(s: Optional[float]) -> str:
    if s is None:
        return "无评分"
    return "≥80" if s >= 80 else "70-80" if s >= 70 else "<70"


def segments(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    keys = {"方向": lambda x: [x["side"]], "币种": lambda x: [x["symbol"]],
            "评分": lambda x: [_score_bucket(x["score"])], "弱项维度": lambda x: x["weak_dims"]}
    out = {}
    for name, fn in keys.items():
        groups: dict[str, list] = {}
        for x in rows:
            for g in fn(x):
                groups.setdefault(g, []).append(x)
        out[name] = {g: stats(v) for g, v in sorted(groups.items())}
    return out


def _proposal(param: str, current: float, suggested: float, why: str) -> Optional[dict[str, Any]]:
    lo, hi = TUNABLE[param]
    suggested = min(hi, max(lo, suggested))
    if suggested <= current:  # 到达上限就不再建议
        return None
    return {"param": param, "current": current, "suggested": suggested, "evidence": why,
            "status": "未验证：先点回测对照，通过后再手动改环境变量"}


def review(rows: list[dict[str, Any]], current: dict[str, float],
           rejections: Optional[dict[str, int]] = None) -> dict[str, Any]:
    """current：{参数名: 当前值}，键见 TUNABLE。"""
    losses = [x for x in rows if x["net"] < 0]
    tags: dict[str, int] = {}
    for x in losses:
        for t in x["tags"]:
            tags[t] = tags.get(t, 0) + 1
    overall, segs = stats(rows), segments(rows)
    out = {"ok": True, "engine": "v2.0-phase4", "overall": overall, "segments": segs,
           "loss_tags": tags, "losses": len(losses), "rejections": rejections or {},
           "recent_mistakes": [{k: x[k] for k in ("signal_id", "symbol", "side", "r", "score", "tags", "closed_at")}
                               for x in sorted(losses, key=lambda x: x["closed_at"] or "", reverse=True)[:10]],
           "param_versions": len({str(sorted(x["params"].items())) for x in rows if x.get("params")}),
           "min_trades": MIN_TRADES, "weaknesses": [], "proposals": []}
    if len(rows) < MIN_TRADES:
        out["note"] = f"已平仓 {len(rows)} 笔，少于 {MIN_TRADES} 笔：只列数字，不下结论、不给建议"
        return out

    for dim, groups in segs.items():
        for g, s in groups.items():
            if s["trades"] >= MIN_SEGMENT and s["avg_r"] < 0 and s["avg_r"] < overall["avg_r"] - 0.1:
                out["weaknesses"].append(f"{dim}={g}：{s['trades']} 笔，平均 {s['avg_r']}R，低于整体 {overall['avg_r']}R")

    share = lambda t: tags.get(t, 0) / len(losses) if len(losses) >= MIN_SEGMENT else 0.0
    found = []
    score_now = current["SIGNAL_MIN_SCORE"]
    low = [x for x in rows if x["score"] is not None and x["score"] < score_now + 10]
    high = [x for x in rows if x["score"] is not None and x["score"] >= score_now + 10]
    if len(low) >= MIN_SEGMENT and len(high) >= MIN_SEGMENT and stats(low)["avg_r"] < 0 < stats(high)["avg_r"]:
        found.append(_proposal("SIGNAL_MIN_SCORE", score_now, score_now + 10,
                               f"评分低于 {score_now + 10:g} 的 {len(low)} 笔平均 {stats(low)['avg_r']}R，"
                               f"以上的 {len(high)} 笔平均 {stats(high)['avg_r']}R"))
    elif share("开仓即走反") >= 0.5:
        found.append(_proposal("SIGNAL_MIN_SCORE", score_now, score_now + 5,
                               f"亏损单中 {share('开仓即走反'):.0%} 开仓即走反，入场质量偏低"))
    if share("两小时内被止损") >= 0.4:
        found.append(_proposal("ATR_STOP_MULT", current["ATR_STOP_MULT"], current["ATR_STOP_MULT"] + 0.5,
                               f"亏损单中 {share('两小时内被止损'):.0%} 两小时内被止损，止损可能太紧"))
    trailed = [x for x in rows if x["tp1"] and x["mfe_r"] is not None]
    if len(trailed) >= MIN_SEGMENT:
        capture = sum(x["r"] for x in trailed) / max(sum(x["mfe_r"] for x in trailed), 1e-9)
        if capture < 0.4:
            found.append(_proposal("TRAIL_ATR_MULT", current["TRAIL_ATR_MULT"], current["TRAIL_ATR_MULT"] + 0.5,
                                   f"到过 TP1 的 {len(trailed)} 笔只拿到最大浮盈的 {capture:.0%}，跟踪可能太紧"))
    out["proposals"] = [p for p in found if p]
    if share("浮盈回吐到止损") >= 0.3:
        out["weaknesses"].append(f"亏损单中 {share('浮盈回吐到止损'):.0%} 曾浮盈 0.7R 以上却打到止损（TP1 固定 1R，暂无对应参数）")
    return out
