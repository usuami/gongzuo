"""v2.0.0-p18：开单漏斗（纯计算，不联网、不下单、不写库）。

把“为什么没开单”拆成每一道关卡各挡掉多少，让调参靠数据而不是猜。
输入是 paper_events / paper_signals 里已经有的记录；工作台信号在校验阶段被拒的原因
以前没有留痕，p18 起记为 SIGNAL_VALIDATION_REJECTED。
"""
from __future__ import annotations

from typing import Any, Optional

_RULES = [
    ("流动性/价差", ("流动性", "24h 成交额", "买卖价差")),
    ("v2 评分不够", ("低于门槛",)),
    ("v2 评分方向与信号不一致", ("评分方向",)),
    ("v2 硬性拦截", ("硬性拦截",)),
    ("BTC 不配合", ("BTC 不配合", "BTC 趋势未知")),
    ("1h/4h 趋势不同向", ("趋势未同向", "趋势")),
    ("盈亏比不足", ("盈亏比",)),
    ("止损距离/ATR 不可用", ("ATR", "止损距离", "摆动低点", "摆动高点")),
    ("仓位/保证金/名义价值限制", ("保证金", "上限", "名义", "最多同时", "仓位")),
    ("同币已有仓/重复", ("已有", "同币", "重复")),
    ("信号过期/价格偏离", ("过期", "偏离")),
]


def bucket(reason: Optional[str]) -> str:
    text = str(reason or "")
    for name, keys in _RULES:
        if any(k in text for k in keys):
            return name
    return "其他"


def _count(reasons: list[Optional[str]]) -> list[dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for r in reasons:
        b = bucket(r)
        item = out.setdefault(b, {"bucket": b, "count": 0, "example": str(r or "")[:80]})
        item["count"] += 1
    return sorted(out.values(), key=lambda x: -x["count"])


def build(hours: float, events: list[dict[str, Any]], signal_status: dict[str, int],
          liq: dict[str, float]) -> dict[str, Any]:
    """events：[{event, detail(dict)}]；signal_status：paper_signals 按 status 的计数；
    liq：{"current_min", "live_min"}（当前档与实盘档的流动性门槛）。"""
    rejected = [e for e in events if e["event"] in ("SIGNAL_VALIDATION_REJECTED", "SIGNAL_GATE_REJECTED", "RISK_REJECTED")]
    reasons = [(e.get("detail") or {}).get("reason") for e in rejected]
    opened = sum(v for k, v in signal_status.items() if str(k).lower().startswith(("opened", "live_opened")))
    by_reason = _count(reasons)
    scans = [e["detail"] for e in events if e["event"] == "LAB_SCAN" and isinstance(e.get("detail"), dict)]
    lab = {"scans": len(scans),
           "symbols_per_scan": round(sum(s.get("symbols", 0) for s in scans) / len(scans), 1) if scans else 0,
           "signals": sum(s.get("signals", 0) for s in scans),
           "opened": sum(s.get("opened", 0) for s in scans),
           "rejected_by_reason": _count([r for s in scans for r, n in (s.get("rejected_reasons") or {}).items() for _ in range(int(n))]),
           "skipped": sorted({s["skipped"] for s in scans if s.get("skipped")})}
    hints: list[str] = []
    total_rej = len(rejected)
    if by_reason and total_rej >= 5 and by_reason[0]["count"] / total_rej >= 0.5:
        top = by_reason[0]
        hints.append(f"工作台信号被拒 {total_rej} 条，其中 {top['count']} 条（{top['count'] / total_rej:.0%}）是“{top['bucket']}”，是最大的瓶颈。")
        if top["bucket"] == "流动性/价差":
            hints.append(f"当前流动性门槛 {liq['current_min']:,.0f} USDT（实盘档 {liq['live_min']:,.0f}）；再放宽只会引入更薄的币，"
                         "滑点和价差风险上升，且这些交易不计入实盘晋级证据。")
    if lab["scans"] and lab["signals"] == 0:
        hints.append(f"实验室最近 {lab['scans']} 轮共扫 {lab['symbols_per_scan']:g} 个币/轮，0 个策略信号。"
                     "策略条件本身严格（离线测试里每根 K 线每个币约 0.6% 触发率），这不是故障，是它该有的节奏。")
    if lab["skipped"]:
        hints.append("实验室有轮次被跳过：" + "；".join(lab["skipped"]))
    if not events and not opened:
        hints.append("这段时间没有收到任何工作台信号，也没有实验室扫描记录：先看本地发送器和实验室线程是否在跑。")
    return {"hours": hours, "webhook": {"opened": opened, "rejected": total_rej, "by_reason": by_reason,
                                        "signal_status": signal_status},
            "lab": lab, "liquidity": liq, "hints": hints}
