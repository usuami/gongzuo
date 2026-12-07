#!/usr/bin/env python3
"""本地 Trend Workbench 直推 Render 的推送器（v1.5.1）。

只做一件事：每轮查本地工作台的 BTC/ETH 1h/4h K 线，1h 与 4h 同向
且价格刚突破最近 20 根摆动高/低点时，才把信号推给 Render 的
POST /webhook/signal。不经过 Telegram 中转下单。

认证：密钥只从环境变量 SIGNAL_WEBHOOK_SECRET 读，绝不写进代码、
绝不打印、绝不写进日志。没设密钥就直接退出，不发任何请求。

去重：同一币 + 同一方向，1 小时内只发一次；方向变了才发新的。
状态记在同目录的 sender-state.json 里（只有币、方向、时间，没有密钥）。

工作台挂了 / 拉不到 K 线时：只记一条日志，正常退出（exit 0），
不死循环、不重试、不发信号。适合挂在定时任务里每 1 分钟跑一轮。
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

WORKBENCH_BASE = os.environ.get("TREND_WORKBENCH_URL", "http://127.0.0.1:43127")
RENDER_WEBHOOK_URL = os.environ.get(
    "RENDER_WEBHOOK_URL",
    "https://gongzuo-d1fc.onrender.com/webhook/signal",
)
STATE_PATH = Path(__file__).resolve().parent / "sender-state.json"
PENDING_PATH = Path(__file__).resolve().parent / "pending-signals.json"
DEDUP_SECONDS = 3600
PENDING_MAX_AGE_SECONDS = 240  # Render webhook 5 分钟过期，提前 1 分钟丢弃
POST_RETRIES = 3
SYMBOLS = ("BTCUSDT", "ETHUSDT")


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def _get_json(url: str, timeout: int = 15) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_closes(symbol: str, interval: str) -> list[float]:
    """从本地工作台拉 K 线，返回按时间正序的收盘价列表。

    2026-12-07 12:34 CST 实测：/api/candles 在本机上会挂起超过 25 秒
    （工作台要现拉币安行情，本机到币安的路由不稳），sender 的 15 秒
    超时每次都会失败，等于永远推不出信号。所以先试 live，失败就退到
    /api/cached-candles（本地已存历史，快），但缓存必须够新鲜才用：
    1h 允许最后根 K 线最多 2 小时旧、4h 最多 5 小时旧，超过就当失败，
    绝不拿几小时前的旧突破当成刚发生的信号往 Render 推。
    """
    live_url = (f"{WORKBENCH_BASE}/api/candles?market=crypto&symbol={symbol}"
                f"&interval={interval}&limit=120")
    try:
        data = _get_json(live_url, timeout=15)
        closes = [float(c["close"]) for c in data.get("candles", [])]
        if len(closes) >= 21:
            return closes
        raise ValueError(f"live K 线不足 21 根（{len(closes)} 根）")
    except Exception as e:
        log(f"{symbol} {interval}：live 拉取失败（{e}），改试缓存 K 线")
    cached_url = (f"{WORKBENCH_BASE}/api/cached-candles?market=crypto&symbol={symbol}"
                  f"&interval={interval}&limit=120")
    data = _get_json(cached_url, timeout=10)
    candles = data.get("candles", [])
    closes = [float(c["close"]) for c in candles]
    if len(closes) < 21:
        raise ValueError(f"{symbol} {interval} 缓存 K 线不足 21 根（{len(closes)} 根）")
    max_age = 7200 if interval == "1h" else 18000
    last_time = candles[-1].get("time")
    if last_time is not None:
        age = time.time() - float(last_time)
        if age > max_age:
            raise ValueError(
                f"{symbol} {interval} 缓存太旧（最后根 {age / 3600:.1f} 小时前），不用")
        log(f"{symbol} {interval}：用缓存 K 线，最后根 {age / 60:.0f} 分钟前")
    return closes


def check_symbol(symbol: str) -> dict | None:
    """判断一个币：1h/4h 同向 + 刚突破摆动高/低点才算信号。

    返回 None 表示没信号；返回 dict 表示要推送的信号（direction/price）。
    """
    h1 = fetch_closes(symbol, "1h")
    h4 = fetch_closes(symbol, "4h")
    last, prev20_1h = h1[-1], h1[-21]
    prev20_4h = h4[-21]
    up_1h, up_4h = last > prev20_1h, h4[-1] > prev20_4h
    if up_1h != up_4h:
        log(f"{symbol}：1h {'涨' if up_1h else '跌'}、4h {'涨' if up_4h else '跌'}，"
            "不对齐，没信号")
        return None
    window = h1[-21:-1]  # 最近 20 根已收盘 K 线
    if up_1h:
        # 做多：最新收盘价突破最近 20 根最高收盘价
        if last <= max(window):
            log(f"{symbol}：1h/4h 同向涨，但 {last} 未突破摆动高点 "
                f"{max(window)}，没信号")
            return None
        return {"direction": "long", "price": last}
    if last >= min(window):
        log(f"{symbol}：1h/4h 同向跌，但 {last} 未跌破摆动低点 "
            f"{min(window)}，没信号")
        return None
    return {"direction": "short", "price": last}


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                          encoding="utf-8")


def post_signal(symbol: str, direction: str, price: float, secret: str,
                body_override: dict | None = None) -> dict:
    """推给 Render。密钥只放在请求头里，不进请求体、不进日志。"""
    now = datetime.now(timezone.utc)
    body = body_override or {
        "symbol": symbol,
        "direction": direction,
        "price": price,
        "source": "trend-workbench",
        "ts": now.isoformat().replace("+00:00", "Z"),
        "id": f"tw-{symbol.lower()}-{direction}-{int(now.timestamp() // 3600)}",
        "created_at": now.timestamp(),
    }
    body = {k: v for k, v in body.items() if k != "created_at"}
    data = json.dumps(body).encode("utf-8")
    last_error = None
    for attempt in range(POST_RETRIES):
        req = urllib.request.Request(
            RENDER_WEBHOOK_URL, data=data, method="POST",
            headers={"Content-Type": "application/json",
                     "X-Webhook-Secret": secret},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                result.setdefault("http_status", resp.status)
                return result
        except urllib.error.HTTPError as e:
            # 4xx 是配置/校验问题，重试不会解决；5xx 可以短暂重试。
            detail = e.read().decode("utf-8", errors="replace")[:500]
            if 400 <= e.code < 500:
                return {"accepted": False, "http_status": e.code,
                        "reason": detail or str(e)}
            last_error = RuntimeError(f"HTTP {e.code}: {detail}")
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            last_error = e
        if attempt + 1 < POST_RETRIES:
            delay = 2 ** attempt
            log(f"Render 推送暂时失败，第 {attempt + 1} 次重试，{delay}s 后再试：{last_error}")
            time.sleep(delay)
    raise RuntimeError(f"Render 推送重试 {POST_RETRIES} 次仍失败：{last_error}")


def load_pending() -> list[dict]:
    try:
        rows = json.loads(PENDING_PATH.read_text(encoding="utf-8"))
        return rows if isinstance(rows, list) else []
    except (OSError, ValueError):
        return []


def save_pending(rows: list[dict]) -> None:
    tmp = PENDING_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(PENDING_PATH)


def flush_pending(secret: str, state: dict, now: float) -> int:
    """重试本地暂存的未送达信号；只保留 Render 仍会接受的新鲜信号。"""
    rows = load_pending()
    keep, delivered = [], 0
    for item in rows:
        created = float(item.get("created_at", 0) or 0)
        if now - created > PENDING_MAX_AGE_SECONDS:
            log(f"暂存信号 {item.get('id', '?')} 已超过有效窗口，丢弃，避免发送过期信号")
            continue
        try:
            result = post_signal(item["symbol"], item["direction"],
                                 float(item["price"]), secret, body_override=item)
        except Exception as e:
            log(f"暂存信号 {item.get('id', '?')} 仍未送达：{e}")
            keep.append(item)
            continue
        if result.get("accepted") is True:
            state[f"{item['symbol']}:{item['direction']}"] = now
            delivered += 1
            log(f"暂存信号 {item['id']} 已送达 Render（{result.get('mode', 'ack')}）")
        elif result.get("duplicate") is True:
            state[f"{item['symbol']}:{item['direction']}"] = now
            log(f"暂存信号 {item['id']} 已在 Render 收到，确认去重")
        else:
            log(f"暂存信号 {item.get('id', '?')} 被 Render 拒绝：{result.get('reason', result)}")
    save_pending(keep)
    return delivered


def main() -> int:
    secret = os.environ.get("SIGNAL_WEBHOOK_SECRET")
    if not secret:
        log("未设置 SIGNAL_WEBHOOK_SECRET，不推送，退出")
        return 0
    state = load_state()
    now = time.time()
    sent = flush_pending(secret, state, now)
    pending = load_pending()
    pending_keys = {(x.get("symbol"), x.get("direction")) for x in pending}
    for symbol in SYMBOLS:
        try:
            sig = check_symbol(symbol)
        except Exception as e:
            # 工作台挂了 / 拉不到 K 线：记一条日志，跳过这个币，不崩。
            log(f"{symbol}：工作台拉取失败（{e}），本轮跳过")
            continue
        if sig is None:
            continue
        key = f"{symbol}:{sig['direction']}"
        last_sent = float(state.get(key, 0) or 0)
        if now - last_sent < DEDUP_SECONDS:
            log(f"{symbol} {sig['direction']}：1 小时内已推过，跳过")
            continue
        if (symbol, sig["direction"]) in pending_keys:
            log(f"{symbol} {sig['direction']}：已有同方向信号待补送，避免重复入队")
            continue
        try:
            result = post_signal(symbol, sig["direction"], sig["price"], secret)
        except Exception as e:
            # 网络暂时中断时先落盘，后续 watchdog 周期继续补送；超过 4 分钟自动过期。
            stamp = datetime.now(timezone.utc)
            pending.append({
                "symbol": symbol, "direction": sig["direction"],
                "price": sig["price"], "source": "trend-workbench",
                "ts": stamp.isoformat().replace("+00:00", "Z"),
                "id": f"tw-{symbol.lower()}-{sig['direction']}-{int(stamp.timestamp())}",
                "created_at": stamp.timestamp(),
            })
            save_pending(pending)
            log(f"{symbol} {sig['direction']}：暂时无法送达，已进入本地补送队列：{e}")
            continue
        if result.get("accepted") is True:
            log(f"{symbol} {sig['direction']} @ {sig['price']}：Render 已确认接收（{result.get('mode', 'ack')}）")
            state[key] = now
            sent += 1
        elif result.get("duplicate") is True:
            log(f"{symbol} {sig['direction']}：Render 确认此前已收到，按重复信号处理")
            state[key] = now
        else:
            log(f"{symbol} {sig['direction']}：Render 已响应但拒绝信号：{result.get('reason', result)}")
    save_state(state)
    log(f"本轮完成，确认送达 {sent} 条，待补送 {len(load_pending())} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
