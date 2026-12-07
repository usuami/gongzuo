#!/usr/bin/env python3
"""
render-signal-service — 两路信号统一服务（v1.8.0，纸面自动交易）

只做信号统一和模拟记录。默认只做模拟，不下真单。

v1.5.0 新增：POST /webhook/signal，本地 Trend Workbench 直推信号给
Render（不再经过 Telegram 中转下单）。认证用环境变量
SIGNAL_WEBHOOK_SECRET（HMAC 常量时间比较），未设则端点关闭（503）。

两路信号源（纯 Python 直调 HTTP，无 Node、无本地服务、无本地脚本）：
  （Meme/AVE 那路已在 v1.4.0 彻底移除，原因见下：BSC Meme 币不在币安合约
   上线，下不了单，所以不拉了；也不再需要 AVE_API_KEY 环境变量。）
  1. Trend Workbench 替代：币安公开 K 线（主）> OKX 公开 K 线 > Kraken 公开 OHLC（备），无需 Key
     币安主路：GET https://api.binance.com/api/v3/klines?symbol=BTCUSDT&interval=1h&limit=100
     币安备路：GET https://data-api.binance.vision/api/v3/klines（同参数）
     OKX：GET https://www.okx.com/api/v5/market/candles?instId=BTC-USDT&bar=1H&limit=100
     同理 bar=4H，以及 ETH-USDT。OKX 返回最新在前，需倒序取收盘价。
     Kraken：GET https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=60
     （同理 interval=240、ETHUSD），返回已按时间正序，取最后 100 根收盘价。
     优先级 v1.3.2：币安 api.binance.com > 币安 data-api.binance.vision > OKX > Kraken，
     按顺序逐个尝试，第一个成功即用，实际用的是哪一路写在 trend.endpoint_used 里。
     币安放第一是因为下单在币安，价格与币安一致；OKX/Kraken 只是币安在 Render 上
     被地区限制（api.binance.com 常返回 451，data-api.binance.vision 在 2026-12-07
     实测返回 418 I'm a teapot）时的兜底。
  2. Telegram 频道：四哥AI监控（@binanceai888）公开网页，无需登录、无需 Bot API、无需 token
     GET https://t.me/s/binanceai888
     帖子只给现价、涨幅、持仓、资金费率、RSI 和信号行（观望 / 派发做空 /
     空单失效·观望 / 周期延续），不给入场价、止损、止盈。
     TG 只做过滤/否决和共振，不单独触发做多或做空。

风控规则（只做模拟，不执行真交易）：
  - 单笔风险 = 当时本金的 1%；仓位由止损距离倒推，名义仓位 = 可亏金额 / 止损幅度。
  - BTC/ETH 最多只持 1 个模拟仓。
  - BTC/ETH 永续：止损/止盈按近期摆动高低点定，盈亏比 >= 1:2 才开；
    可以加杠杆，但杠杆只是按风险倒推算出来的倍数，绝不因加杠杆放大风险。
    止盈分两档：TP1 卖一半，TP2 全平。
  - 1h 与 4h 趋势不同向时不新开单；已有持仓仍按原止损/止盈管理。
  - TG 规则：观望类得 0 分；派发做空拦截多单、TG 单独不开空（只有当别路已为
    同一币判定出做空时，TG 派发做空才算做空共振 +10）；资金费率绝对值 >= 0.001、
    RSI >= 85、已离底 >= 35% 任一触发即拦截多单；TG 共振 +10 只在信号既不是
    派发做空、也不是观望类，且未被拦截线拦住、同一币已在趋势信号列表里时才给。

实盘开关（默认关闭，见 _live_trading_status，v1.4.0 下单函数已实现）：
  - 环境变量 LIVE_TRADING=false 为默认，DRY_RUN=true 为默认。
    真发单必须同时满足：LIVE_TRADING=true 且 DRY_RUN=false 且
    BINANCE_API_KEY / BINANCE_API_SECRET 都已由用户自己在 Render 设好。
    缺任一条件就只做模拟 / 演练，绝不调用币安下单接口。
    用户原话是“先不下”，所以出厂状态就是只演练不发单。
  - 只允许 BTCUSDT / ETHUSDT 永续，白名单外（含所有 Meme BSC 土狗）
    一律不走实盘，只能记模拟单；最多只持 1 个实盘仓；RR < 1:2、
    名义价值 < 5 USDT、所需杠杆 > 5x 的一律不开。
  - 本服务不实现提现，任何提现相关调用一律拒绝。

轻量说明（Render 512 MB）：
  - Python  only，无 Node、无 Trend Workbench 服务、无子进程、无后台线程、
    无大内存缓存；每次请求现拉现算、用完即丢。
  - requirements.txt 只有 fastapi、uvicorn、requests。
  - Render 上用单实例、单 worker 启动：
    uvicorn main:app --host 0.0.0.0 --port $PORT --workers 1

用法：uvicorn main:app --host 127.0.0.1 --port 8000
端点：GET /health /signals /paper；POST /trade/dry-run /trade/live /webhook/signal
"""

import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import requests
from fastapi import Body, FastAPI, Header, Request
from fastapi.responses import HTMLResponse, JSONResponse

# ---------------------------------------------------------------- 配置
TELEGRAM_CHANNEL_URL = "https://t.me/s/binanceai888"
TELEGRAM_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "Chrome/120.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml",
}
TELEGRAM_MAX_POSTS = 20

BINANCE_KLINES_URL = "https://api.binance.com/api/v3/klines"
# 币安备路：data-api.binance.vision，同参数。v1.3.2 起币安重新排第一，
# api.binance.com 在 Render 上常返回 451，vision 在 2026-12-07 实测
# 返回 418 I'm a teapot，两路都可能被挡，挡住时自动往后走 OKX/Kraken。
BINANCE_VISION_KLINES_URL = "https://data-api.binance.vision/api/v3/klines"
OKX_CANDLES_URL = "https://www.okx.com/api/v5/market/candles"
# Kraken 公开 OHLC，无需 Key。OKX 不通时改调 Kraken。
KRAKEN_OHLC_URL = "https://api.kraken.com/0/public/OHLC"

LEDGER_PATH = os.environ.get(
    "PAPER_LEDGER",
    str(Path.home() / "workspace/paper-trading-5u.md"),
)

# AI 资金授权上限：不是交易所账户余额，而是 AI 在本系统内可用于计算仓位的额度。
# 默认 15 USDT 仅为模拟盘初始值；实盘前仍必须读取币安真实可用余额并取两者较小值。
def _initial_ai_capital() -> float:
    try:
        value = float(os.environ.get("AI_CAPITAL_USDT", "15"))
        return value if 0.01 <= value <= 100000 else 15.0
    except (TypeError, ValueError):
        return 15.0

AI_SETTINGS_PATH = Path(os.environ.get(
    "NEXUS_SETTINGS_PATH", str(Path.home() / "workspace/nexus-settings.json")
))
_AI_CAPITAL_USDT = _initial_ai_capital()
try:
    _saved_settings = json.loads(AI_SETTINGS_PATH.read_text(encoding="utf-8"))
    _saved_capital = float(_saved_settings.get("ai_capital_usdt", _AI_CAPITAL_USDT))
    if 0.01 <= _saved_capital <= 100000:
        _AI_CAPITAL_USDT = _saved_capital
except (OSError, ValueError, TypeError, AttributeError):
    pass

# Telegram 过滤线（2026-12-07 用户确认：TG 只做过滤/否决和共振）
TG_FUNDING_MAX_ABS = 0.001
TG_RSI_MAX = 85
TG_OFF_BOTTOM_MAX = 35.0

# ---------------------------------------------------------------- 实盘开关（默认关闭）
# v1.4.0：下单函数已实现，但默认仍不下真单。
# 真正发单必须同时满足三条，缺一不可：
#   LIVE_TRADING=true（默认 false） AND DRY_RUN=false（默认 true）
#   AND BINANCE_API_KEY + BINANCE_API_SECRET 都已由用户自己在 Render 设好。
# 只要有一条不满足，就只做模拟 / 演练，绝不调用币安下单接口。
# 用户原话是“先不下”，所以出厂状态就是 DRY_RUN=true，只演练不发单。
BINANCE_FAPI_BASE = "https://fapi.binance.com"
# 实盘白名单：BTC/ETH/SOL/XRP/DOGE 永续。Meme BSC 土狗不在币安合约
# 上线，任何其他币一律不走实盘，只能记模拟单。
# 步长与最小名义以币安合约实际规则为准（2026-12-07 核对）：
# BTC 步长 0.001、最小名义 50 USDT；ETH 步长 0.001、最小名义 20 USDT；
# SOL 步长 0.01、XRP 步长 0.1、DOGE 步长 1，最小名义都是 5 USDT。
# 注意 ETH 步长是 0.001 不是 0.01（旧代码写 0.01 偏保守，已修正）。
LIVE_ALLOWLIST: dict[str, dict[str, float]] = {
    "BTCUSDT": {"step": 0.001, "min_qty": 0.001},
    "ETHUSDT": {"step": 0.001, "min_qty": 0.001},
    "SOLUSDT": {"step": 0.01, "min_qty": 0.01},
    "XRPUSDT": {"step": 0.1, "min_qty": 0.1},
    "DOGEUSDT": {"step": 1, "min_qty": 1},
}
# 各币最小名义价值（币安合约实际值，2026-12-07 核对；不在表里的币默认 5）。
MIN_NOTIONAL_BY_SYMBOL: dict[str, float] = {
    "BTCUSDT": 50.0,
    "ETHUSDT": 20.0,
    "SOLUSDT": 5.0,
    "XRPUSDT": 5.0,
    "DOGEUSDT": 5.0,
}
MIN_NOTIONAL_USDT = 5.0  # 不在上表里的币的默认最小名义价值
MAX_LEVERAGE = 5  # 永续杠杆上限（5U 计划原定上限）
RISK_PER_TRADE = 0.01  # 单笔风险 = 本金的 1%
# 本进程内已开实盘仓（单 worker 内存记录，最多 1 个）。服务重启即清空，
# 不是持久账本；真正的持仓以币安账户为准，下单前仍会再次校验。
_OPEN_LIVE_POSITIONS: dict[str, dict[str, Any]] = {}

# ---------------------------------------------------------------- Webhook（v1.5.0）
# 本地 Trend Workbench 直推信号给 Render，不再经过 Telegram 中转下单。
# 认证：环境变量 SIGNAL_WEBHOOK_SECRET，请求头 X-Webhook-Secret 或
# Authorization: Bearer <secret>，用 hmac.compare_digest 常量时间比较。
# 未设该环境变量时端点直接关闭（503），绝不接受无密钥推送。
# 密钥只从环境变量读，绝不写进代码、仓库、日志；日志里只记信号 id 和币种。
WEBHOOK_ALLOWLIST = {"BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT"}
# 币种 -> fetch_trend() 返回的趋势字段名，供 webhook 校验与回执共用。
_TREND_KEY = {"BTCUSDT": "btc", "ETHUSDT": "eth", "SOLUSDT": "sol",
              "XRPUSDT": "xrp", "DOGEUSDT": "doge"}
WEBHOOK_MAX_AGE_SECONDS = 300  # 信号时间戳超过 5 分钟视为过期
WEBHOOK_DEDUP_SECONDS = 3600  # 同一 id 1 小时内重复推送只记一次
BINANCE_VIP0_TAKER_RATE = 0.0005  # 仅作账户费率接口不可用时的参考值；实际费率以账户接口为准
_FEE_RATE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_FEE_CACHE_TTL_SECONDS = 300
# 已见过的 webhook 信号 id -> 收到时间（秒）。只做 1 小时去重，服务重启即清空。
_WEBHOOK_SEEN_IDS: dict[str, float] = {}
# 最近接受的 webhook 候选（纸面模式也记），最多保留 20 条，供 /signals 展示。
# 不是持久账本，服务重启即清空；真正的模拟仓以 5U 模拟盘账本为准。
_WEBHOOK_CANDIDATES: list[dict[str, Any]] = []

# v1.8.0 paper-trading database. Use a Render Persistent Disk path in production.
PAPER_DB_PATH = os.environ.get("PAPER_DB_PATH", "/var/data/paper-trading.sqlite3")
PAPER_MAX_OPEN_POSITIONS = 1


def _paper_connect() -> sqlite3.Connection:
    path = Path(PAPER_DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=20000")
    return conn


def _paper_init() -> None:
    with _paper_connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS paper_signals (
            signal_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, direction TEXT NOT NULL,
            payload_json TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
            created_at TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS paper_positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, signal_id TEXT UNIQUE NOT NULL,
            symbol TEXT NOT NULL, side TEXT NOT NULL, entry REAL NOT NULL,
            stop REAL NOT NULL, tp1 REAL NOT NULL, tp2 REAL NOT NULL,
            quantity REAL NOT NULL, remaining_qty REAL NOT NULL,
            tp1_done INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL,
            realized_pnl REAL NOT NULL DEFAULT 0, fees_paid REAL NOT NULL DEFAULT 0,
            opened_at TEXT NOT NULL, closed_at TEXT, last_price REAL,
            preview_json TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS paper_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, signal_id TEXT, event TEXT NOT NULL,
            detail_json TEXT NOT NULL, created_at TEXT NOT NULL)""")
        conn.commit()


def _paper_event(conn: sqlite3.Connection, signal_id: str | None,
                 event: str, detail: dict[str, Any]) -> None:
    conn.execute("INSERT INTO paper_events(signal_id,event,detail_json,created_at) VALUES(?,?,?,?)",
                 (signal_id, event, json.dumps(detail, ensure_ascii=False), _now_iso()))


def _paper_open_from_webhook(record: dict[str, Any], preview: dict[str, Any]) -> dict[str, Any]:
    """Persist a simulated position only; this function has no exchange calls."""
    _paper_init()
    with _paper_connect() as conn:
        if conn.execute("SELECT 1 FROM paper_signals WHERE signal_id=?", (record["signal_id"],)).fetchone():
            return {"opened": False, "reason": "signal_id 已存在，持久化去重"}
        existing = conn.execute("SELECT symbol FROM paper_positions WHERE status='OPEN' LIMIT 1").fetchone()
        if existing:
            conn.execute("INSERT INTO paper_signals VALUES(?,?,?,?,?,?,?)", (
                record["signal_id"], record["symbol"], record["direction"],
                json.dumps(record, ensure_ascii=False), "rejected", "已有模拟仓："+existing["symbol"], _now_iso()))
            _paper_event(conn, record["signal_id"], "REJECTED", {"reason": "已有模拟仓", "open_symbol": existing["symbol"]})
            conn.commit()
            return {"opened": False, "reason": "已有一个模拟仓，最多同时持有一个"}
        conn.execute("INSERT INTO paper_signals VALUES(?,?,?,?,?,?,?)", (
            record["signal_id"], record["symbol"], record["direction"],
            json.dumps(record, ensure_ascii=False), "opened", None, _now_iso()))
        conn.execute("""INSERT INTO paper_positions(
            signal_id,symbol,side,entry,stop,tp1,tp2,quantity,remaining_qty,
            tp1_done,status,opened_at,last_price,preview_json)
            VALUES(?,?,?,?,?,?,?,?,?,0,'OPEN',?,?,?)""", (
            record["signal_id"], record["symbol"], record["direction"],
            float(preview["entry"]), float(preview["stop"]), float(preview["tp1"]),
            float(preview["tp2"]), float(preview["quantity"]), float(preview["quantity"]),
            _now_iso(), float(preview["entry"]), json.dumps(preview, ensure_ascii=False)))
        _paper_event(conn, record["signal_id"], "OPENED", {"symbol": record["symbol"], "side": record["direction"], "entry": preview["entry"], "quantity": preview["quantity"], "stop": preview["stop"], "tp1": preview["tp1"], "tp2": preview["tp2"]})
        conn.commit()
        return {"opened": True, "position_id": conn.execute("SELECT last_insert_rowid()").fetchone()[0],
                "quantity": preview["quantity"], "entry": preview["entry"]}


def _paper_close_piece(conn: sqlite3.Connection, pos: sqlite3.Row,
                       qty: float, exit_price: float, event: str) -> float:
    sign = 1.0 if pos["side"] == "LONG" else -1.0
    pnl = (exit_price - float(pos["entry"])) * qty * sign
    # Estimate taker fee on entry+exit notional at 0.05% each side.
    fee = (float(pos["entry"]) + exit_price) * qty * 0.0005
    conn.execute("UPDATE paper_positions SET realized_pnl=realized_pnl+?, fees_paid=fees_paid+?, remaining_qty=MAX(0,remaining_qty-?), last_price=? WHERE id=?",
                 (pnl, fee, qty, exit_price, pos["id"]))
    _paper_event(conn, pos["signal_id"], event, {"quantity": qty, "exit_price": exit_price, "gross_pnl": round(pnl, 8), "fee": round(fee, 8)})
    return pnl-fee


def _paper_engine_cycle() -> dict[str, Any]:
    """Close-based simulated position manager. It never calls Binance order APIs."""
    _paper_init()
    trend = fetch_trend()
    prices = {}
    for key, symbol in (("btc", "BTCUSDT"), ("eth", "ETHUSDT"), ("sol", "SOLUSDT"), ("xrp", "XRPUSDT"), ("doge", "DOGEUSDT")):
        prices[symbol] = ((trend.get(key) or {}).get("h1") or {}).get("last")
    actions=[]
    with _paper_connect() as conn:
        rows=conn.execute("SELECT * FROM paper_positions WHERE status='OPEN'").fetchall()
        for pos in rows:
            price=prices.get(pos["symbol"])
            if not price or not math.isfinite(float(price)) or float(price)<=0:
                actions.append({"signal_id":pos["signal_id"],"action":"skipped_no_price"}); continue
            price=float(price); side=pos["side"]
            stop_hit = price <= pos["stop"] if side=="LONG" else price >= pos["stop"]
            tp1_hit = price >= pos["tp1"] if side=="LONG" else price <= pos["tp1"]
            tp2_hit = price >= pos["tp2"] if side=="LONG" else price <= pos["tp2"]
            if stop_hit:
                qty=float(pos["remaining_qty"])
                _paper_close_piece(conn,pos,qty,float(pos["stop"]),"STOP_LOSS")
                conn.execute("UPDATE paper_positions SET status='CLOSED',closed_at=? WHERE id=?",(_now_iso(),pos["id"]))
                actions.append({"signal_id":pos["signal_id"],"action":"STOP_LOSS","exit":pos["stop"]})
                continue
            if tp1_hit and not pos["tp1_done"]:
                qty=min(float(pos["remaining_qty"]),float(pos["quantity"])/2.0)
                _paper_close_piece(conn,pos,qty,float(pos["tp1"]),"TP1_HALF_CLOSE")
                conn.execute("UPDATE paper_positions SET tp1_done=1 WHERE id=?",(pos["id"],))
                actions.append({"signal_id":pos["signal_id"],"action":"TP1_HALF_CLOSE","exit":pos["tp1"]})
            # Re-read after TP1 to obtain remaining quantity.
            current=conn.execute("SELECT * FROM paper_positions WHERE id=?",(pos["id"],)).fetchone()
            if tp2_hit and current and current["status"]=="OPEN" and current["remaining_qty"]>0:
                qty=float(current["remaining_qty"])
                _paper_close_piece(conn,current,qty,float(pos["tp2"]),"TP2_FINAL_CLOSE")
                conn.execute("UPDATE paper_positions SET status='CLOSED',closed_at=? WHERE id=?",(_now_iso(),pos["id"]))
                actions.append({"signal_id":pos["signal_id"],"action":"TP2_FINAL_CLOSE","exit":pos["tp2"]})
            else:
                conn.execute("UPDATE paper_positions SET last_price=? WHERE id=?",(price,pos["id"]))
        conn.commit()
    return {"ok":True,"mode":"paper","prices":prices,"actions":actions,"source_ok":trend.get("ok"),"source_error":trend.get("error"),"checked_at":_now_iso()}


def _paper_snapshot() -> dict[str, Any]:
    _paper_init()
    with _paper_connect() as conn:
        open_rows=conn.execute("SELECT * FROM paper_positions WHERE status='OPEN' ORDER BY id DESC").fetchall()
        closed=conn.execute("SELECT * FROM paper_positions WHERE status='CLOSED' ORDER BY id DESC LIMIT 50").fetchall()
        all_positions=conn.execute("SELECT realized_pnl,fees_paid FROM paper_positions").fetchall()
        signal_rows=conn.execute("SELECT * FROM paper_signals ORDER BY created_at DESC LIMIT 50").fetchall()
        events=conn.execute("SELECT * FROM paper_events ORDER BY id DESC LIMIT 100").fetchall()
    def rowdict(r):
        d=dict(r); d["preview"]=json.loads(d.pop("preview_json")) if "preview_json" in d else None; return d
    realized=sum(float(r["realized_pnl"])-float(r["fees_paid"]) for r in all_positions)
    unrealized=0.0
    for r in open_rows:
        mark=float(r["last_price"] or r["entry"])
        sign=1.0 if r["side"]=="LONG" else -1.0
        unrealized += (mark-float(r["entry"])) * float(r["remaining_qty"]) * sign
    return {"exists":True,"mode":"paper","db_path":PAPER_DB_PATH,"has_position":bool(open_rows),
            "open_positions":[rowdict(r) for r in open_rows],"closed_positions":[rowdict(r) for r in closed],
            "signals":[{**dict(r),"payload":json.loads(r["payload_json"])} for r in signal_rows],
            "events":[{**dict(r),"detail":json.loads(r["detail_json"])} for r in events],
            "realized_pnl_usdt":round(realized,8),"unrealized_pnl_usdt":round(unrealized,8),
            "equity_usdt":round(_AI_CAPITAL_USDT+realized+unrealized,8),
            "ai_capital_usdt":_AI_CAPITAL_USDT}


def _env_bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _dry_run_enabled() -> bool:
    """DRY_RUN 默认 true：只演练、不发单。设 false 才允许真发单。"""
    return _env_bool("DRY_RUN", True)


def _live_trading_status() -> dict[str, Any]:
    """返回实盘开关状态。

    live_trading=True 仅当 LIVE_TRADING=true 且 DRY_RUN=false 且
    BINANCE_API_KEY + BINANCE_API_SECRET 齐全。其他任何情况都只做模拟。
    本服务不实现提现；任何提现调用都不存在。
    """
    requested = _env_bool("LIVE_TRADING", False)
    dry_run = True  # v1.8.0: force paper mode; live trading hard-locked in code.
    has_key = bool(os.environ.get("BINANCE_API_KEY"))
    has_secret = bool(os.environ.get("BINANCE_API_SECRET"))
    base = {"live_trading_requested": requested, "dry_run": True,
            "binance_keys_present": bool(has_key and has_secret),
            "live_trading_hard_locked": True}
    return {**base, "live_trading": False, "paper_only": True,
            "reason": "v1.8.0 实盘交易代码级硬锁：仅允许模拟交易"}
    if not requested:
        return {**base, "live_trading": False, "paper_only": True,
                "reason": "LIVE_TRADING 未开启（默认 false），只做模拟"}
    if dry_run:
        return {**base, "live_trading": False, "paper_only": True,
                "reason": "DRY_RUN=true（默认），只演练、不发真单；"
                          "真下单需把 DRY_RUN 设为 false"}
    if not (has_key and has_secret):
        return {**base, "live_trading": False, "paper_only": True,
                "reason": "LIVE_TRADING=true 且 DRY_RUN=false，"
                          "但 BINANCE_API_KEY/BINANCE_API_SECRET 未齐全，仍按模拟跑"}
    return {**base, "live_trading": True, "paper_only": False,
            "reason": "LIVE_TRADING=true、DRY_RUN=false、币安 Key 齐全，实盘已开启"}


def _round_down_qty(qty: float, step: float) -> float:
    return math.floor(qty / step) * step


def _build_order_preview(payload: dict[str, Any]) -> dict[str, Any]:
    """按 5U 规则算出下单预览，不发任何请求、不记仓。

    入参：symbol（BTCUSDT/ETHUSDT/SOLUSDT/XRPUSDT/DOGEUSDT）、side（LONG/SHORT）、entry、stop、
    tp1、tp2、equity_usdt（默认 AI 资金上限）。
    校验：白名单、方向与止损/止盈顺序、RR >= 1:2（按 TP2 算）、
    单笔风险 1%、名义仓位 = 风险 / 止损幅度、数量按步长向下取整、
    名义价值 >= 该币最小名义（BTC 50、ETH 20、SOL/XRP/DOGE 5 USDT）、所需杠杆 <= 5x、TP1 能分出半仓。
    非白名单币（含所有 Meme BSC 土狗）直接返回 paper_only，
    理由写明“该币未在币安合约上线”。
    """
    symbol = str(payload.get("symbol") or "").strip().upper()
    if symbol not in LIVE_ALLOWLIST:
        return {"ok": False, "paper_only": True, "executed": False,
                "symbol": symbol or None,
                "reason": f"{symbol or '未知币'} 未在币安合约白名单 "
                          "(仅 BTCUSDT/ETHUSDT/SOLUSDT/XRPUSDT/DOGEUSDT)，Meme BSC 土狗不在币安合约上线，"
                          "币安上下不了，只能记模拟单"}
    side_raw = str(payload.get("side") or "LONG").strip().upper()
    if side_raw in ("LONG", "BUY"):
        side, binance_side = "LONG", "BUY"
    elif side_raw in ("SHORT", "SELL"):
        side, binance_side = "SHORT", "SELL"
    else:
        return {"ok": False, "paper_only": False, "symbol": symbol,
                "reason": f"side 只能是 LONG/SHORT，收到 {side_raw}"}
    entry = _f(payload.get("entry"))
    stop = _f(payload.get("stop"))
    tp1 = _f(payload.get("tp1"))
    tp2 = _f(payload.get("tp2"))
    equity_requested = _f(payload.get("equity_usdt"), _AI_CAPITAL_USDT)
    equity = min(equity_requested, _AI_CAPITAL_USDT) if equity_requested and equity_requested > 0 else None
    if entry is None or stop is None or tp1 is None or tp2 is None \
            or equity is None or entry <= 0 or stop <= 0 \
            or tp1 <= 0 or tp2 <= 0 or equity <= 0:
        return {"ok": False, "paper_only": False, "symbol": symbol,
                "reason": "entry/stop/tp1/tp2/equity_usdt 必须都是大于 0 的数字"}
    if side == "LONG" and not (stop < entry < tp1 < tp2):
        return {"ok": False, "paper_only": False, "symbol": symbol,
                "reason": "做多要求 stop < entry < tp1 < tp2，价格顺序不对"}
    if side == "SHORT" and not (stop > entry > tp1 > tp2):
        return {"ok": False, "paper_only": False, "symbol": symbol,
                "reason": "做空要求 stop > entry > tp1 > tp2，价格顺序不对"}
    stop_dist = abs(entry - stop)
    tp2_dist = abs(tp2 - entry)
    rr = tp2_dist / stop_dist if stop_dist else 0.0
    if rr < 2.0:
        return {"ok": False, "paper_only": False, "symbol": symbol,
                "reason": f"盈亏比 {rr:.2f} < 1:2，按 5U 规则不开单"}
    risk_usdt = equity * RISK_PER_TRADE
    stop_frac = stop_dist / entry
    nominal = risk_usdt / stop_frac if stop_frac else 0.0
    step = LIVE_ALLOWLIST[symbol]["step"]
    qty = _round_down_qty(nominal / entry, step)
    notional = qty * entry
    min_notional = MIN_NOTIONAL_BY_SYMBOL.get(symbol, MIN_NOTIONAL_USDT)
    if qty <= 0 or notional < min_notional:
        return {"ok": False, "paper_only": False, "symbol": symbol,
                "reason": f"算出的数量 {qty} / 名义价值 {notional:.2f} USDT "
                          f"低于 {symbol} 币安合约最小名义价值 {min_notional} USDT，"
                          "本金太小开不了这单（小本金时常因最小名义价值被挡，"
                          "需等本金变大或止损更近）"}
    leverage_needed = nominal / equity if equity else 0.0
    if leverage_needed > MAX_LEVERAGE:
        return {"ok": False, "paper_only": False, "symbol": symbol,
                "reason": f"所需杠杆 {leverage_needed:.1f}x 超过上限 "
                          f"{MAX_LEVERAGE}x，按 5U 规则不开单"}
    leverage = max(1, math.ceil(leverage_needed))
    tp1_qty = _round_down_qty(qty / 2.0, step)
    if tp1_qty < step:
        return {"ok": False, "paper_only": False, "symbol": symbol,
                "reason": f"数量 {qty} 太小，分不出 TP1 半仓（步长 {step}），不开单"}
    return {
        "ok": True, "paper_only": False, "symbol": symbol, "side": side,
        "binance_side": binance_side, "entry": entry, "stop": stop,
        "tp1": tp1, "tp2": tp2, "equity_usdt": equity,
        "ai_capital_usdt": _AI_CAPITAL_USDT,
        "capital_capped": bool(equity_requested and equity_requested > _AI_CAPITAL_USDT),
        "risk_usdt": round(risk_usdt, 4),
        "stop_distance_pct": round(stop_frac * 100, 4),
        "reward_risk": round(rr, 2),
        "nominal_usdt": round(nominal, 2),
        "quantity": qty, "notional_usdt": round(notional, 2),
        "tp1_quantity": tp1_qty,
        "tp2_quantity": round(qty - tp1_qty, 6),
        "leverage": leverage,
        "order_type": "MARKET",
        "stop_type": "STOP_MARKET", "tp_type": "TAKE_PROFIT_MARKET",
    }


def _binance_futures_signed_request(method: str, path: str,
                                    params: dict[str, Any]) -> dict[str, Any]:
    """向币安 USDT 合约（fapi）发 HMAC-SHA256 签名请求。

    供币安 USDT 合约签名接口使用。Key/Secret 只从环境变量读取，绝不写进
    代码、日志或返回值。手续费读取只需要 API Key 的读取权限；本服务不实现提现。
    """
    api_key = os.environ.get("BINANCE_API_KEY", "")
    api_secret = os.environ.get("BINANCE_API_SECRET", "")
    if not api_key or not api_secret:
        raise RuntimeError("BINANCE_API_KEY/BINANCE_API_SECRET 未设置")
    body = dict(params)
    body["timestamp"] = int(time.time() * 1000)
    body["recvWindow"] = 5000
    query = urllib.parse.urlencode(body)
    signature = hmac.new(api_secret.encode(), query.encode(),
                         hashlib.sha256).hexdigest()
    url = f"{BINANCE_FAPI_BASE}{path}?{query}&signature={signature}"
    resp = requests.request(
        method, url,
        headers={"X-MBX-APIKEY": api_key, "Accept": "application/json"},
        timeout=20,
    )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict) and data.get("code"):
        raise RuntimeError(f"币安返回错误 {data.get('code')}: {data.get('msg')}")
    return data


def execute_live_order(order: dict[str, Any]) -> dict[str, Any]:
    """实盘下单（v1.4.0 已实现，但默认关闭）。

    守卫顺序：白名单与 5U 校验（_build_order_preview）→ 实盘开关
    （LIVE_TRADING=true 且 DRY_RUN=false 且 Key 齐全）→ 最多 1 个实盘仓
    → 先设杠杆，再市价开仓，再挂止损（STOP_MARKET 全平）和止盈
    （TP1 减半仓 TAKE_PROFIT_MARKET，TP2 全平 TAKE_PROFIT_MARKET）。
    DRY_RUN=true 或开关未开时只返回预览，绝不发请求。非白名单币
    永远走模拟，不会发到币安。提现不在本服务的能力范围内，没有任何
    提现调用。
    """
    preview = _build_order_preview(order)
    if not preview.get("ok"):
        return {"executed": False, "dry_run": _dry_run_enabled(),
                "sent_to_binance": False, **preview}
    status = _live_trading_status()
    if not status["live_trading"]:
        return {"executed": False, "dry_run": status["dry_run"],
                "sent_to_binance": False, "preview": preview,
                "reason": f"实盘未开启：{status['reason']}，只返回预览，未发单"}
    symbol = preview["symbol"]
    if _OPEN_LIVE_POSITIONS and symbol not in _OPEN_LIVE_POSITIONS:
        return {"executed": False, "dry_run": False, "sent_to_binance": False,
                "preview": preview,
                "reason": "已有 1 个实盘仓在持仓中，最多只持 1 仓，不开新单"}
    try:
        # 1) 设杠杆（仅合约权限，不涉及提现）。
        _binance_futures_signed_request(
            "POST", "/fapi/v1/leverage",
            {"symbol": symbol, "leverage": preview["leverage"]})
        # 2) 市价开仓。
        entry_resp = _binance_futures_signed_request(
            "POST", "/fapi/v1/order",
            {"symbol": symbol, "side": preview["binance_side"],
             "type": "MARKET", "quantity": preview["quantity"]})
        # 3) 止损：STOP_MARKET，全平。
        sl_resp = _binance_futures_signed_request(
            "POST", "/fapi/v1/order",
            {"symbol": symbol, "side": "SELL" if preview["binance_side"] == "BUY" else "BUY",
             "type": "STOP_MARKET", "stopPrice": preview["stop"],
             "closePosition": "true"})
        # 4) TP1：减半仓。
        tp1_resp = _binance_futures_signed_request(
            "POST", "/fapi/v1/order",
            {"symbol": symbol, "side": "SELL" if preview["binance_side"] == "BUY" else "BUY",
             "type": "TAKE_PROFIT_MARKET", "stopPrice": preview["tp1"],
             "quantity": preview["tp1_quantity"], "reduceOnly": "true"})
        # 5) TP2：剩余全平。
        tp2_resp = _binance_futures_signed_request(
            "POST", "/fapi/v1/order",
            {"symbol": symbol, "side": "SELL" if preview["binance_side"] == "BUY" else "BUY",
             "type": "TAKE_PROFIT_MARKET", "stopPrice": preview["tp2"],
             "closePosition": "true"})
    except Exception as e:
        return {"executed": False, "dry_run": False, "sent_to_binance": True,
                "preview": preview,
                "reason": f"币安下单中途失败（可能已部分成交，请立即去币安 App 查持仓/委托）：{e}",
                "warning": "部分委托可能已成交，不要重复下单，先去币安 App 核对"}
    _OPEN_LIVE_POSITIONS[symbol] = {
        "side": preview["side"], "quantity": preview["quantity"],
        "entry_order_id": entry_resp.get("orderId"),
        "time": _now_iso(),
    }
    return {"executed": True, "dry_run": False, "sent_to_binance": True,
            "preview": preview,
            "entry_order": {k: entry_resp.get(k) for k in ("orderId", "symbol", "side", "status", "executedQty", "avgPrice") if k in entry_resp},
            "stop_order": {k: sl_resp.get(k) for k in ("orderId", "symbol", "side", "status") if k in sl_resp},
            "tp1_order": {k: tp1_resp.get(k) for k in ("orderId", "symbol", "side", "status") if k in tp1_resp},
            "tp2_order": {k: tp2_resp.get(k) for k in ("orderId", "symbol", "side", "status") if k in tp2_resp}}


# ---------------------------------------------------------------- 工具
def _f(v: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _trend_from_closes(closes: list[float]) -> dict[str, Any]:
    """返回最近收盘价、20 根前收盘价、是否上涨。不足 21 根则无法判断。"""
    if len(closes) < 21:
        return {"closes": len(closes), "last": None, "prev20": None, "up": None}
    last, prev20 = closes[-1], closes[-21]
    return {"closes": len(closes), "last": last, "prev20": prev20, "up": last > prev20}


# ---------------------------------------------------------------- 信号源 1：Telegram（四哥AI监控 @binanceai888）
def _strip_html(text: str) -> str:
    """去掉 HTML 标签并解码常见实体，得到纯文本。"""
    import html as _html
    text = re.sub(r"<[^>]+>", " ", text)
    return _html.unescape(text)


def _classify_tg_signal(signal: str) -> str:
    """把 TG 信号行归类：distribution_short / watch / short_invalid_watch /
    cycle_continuation / unknown。"""
    if "派发做空" in signal:
        return "distribution_short"
    if "空单失效" in signal:
        return "short_invalid_watch"
    if "周期延续" in signal:
        return "cycle_continuation"
    if "观望" in signal:
        return "watch"
    return "unknown"


def fetch_telegram() -> dict[str, Any]:
    """拉 TG 公开频道页 https://t.me/s/binanceai888，解析最近帖子。

    无需登录、无需 Bot API、无需 token。只解析同时含现价和信号行的
    信号帖（新闻帖如 $6M 这类不含现价/信号的直接跳过）；按币去重，
    保留每币最新一则。TG 不给入场价、止损、止盈，所以这里只产出
    过滤/共振用的候选记录，不单独触发任何方向的开单。
    """
    out: dict[str, Any] = {
        "source": "telegram",
        "channel": "binanceai888",
        "ok": False,
        "counts": {"posts_parsed": 0, "symbols": 0, "watch": 0,
                   "distribution_short": 0, "short_invalid_watch": 0,
                   "cycle_continuation": 0, "unknown": 0},
        "candidates": [],
        "blocked": [],
        "by_symbol": {},
        "error": None,
    }
    try:
        resp = requests.get(TELEGRAM_CHANNEL_URL, headers=TELEGRAM_HEADERS, timeout=20)
        resp.raise_for_status()
        html = resp.text
    except Exception as e:
        out["error"] = f"telegram fetch failed: {e}"
        return out

    # 按帖子切分：每则帖子带 data-post="binanceai888/<id>"。
    blocks = re.split(r'data-post="binanceai888/\d+"', html)
    by_symbol: dict[str, dict[str, Any]] = {}
    for block in blocks[1:]:
        # 只取本则帖子的正文区，避免串到下一则；正文在
        # tgme_widget_message_text 内，取到下一个 widget 标记为止。
        m = re.search(r'tgme_widget_message_text[^>]*>(.*?)</div>', block, re.S)
        if not m:
            continue
        text = _strip_html(m.group(1))
        text = re.sub(r"[ \t]+", " ", text)
        if "现价" not in text or "信号" not in text:
            continue
        sym_m = re.search(r"\$([A-Za-z0-9]+)", text)
        if not sym_m:
            continue
        symbol = sym_m.group(1).upper()
        # 币名至少含一个字母，排除纯数字/纯 $ 金额误认（如 $6M 出现在新闻帖里，
        # 这里现价/信号双重条件已挡住，仍再加一道字母检查）。
        if not re.search(r"[A-Z]", symbol):
            continue
        price_m = re.search(r"现价：\$([0-9.]+)", text)
        fund_m = re.search(r"资金费率：\s*([+-]?[0-9.]+)%", text)
        rsi_m = re.search(r"RSI\s*(\d+)", text)
        off_m = re.search(r"已离底\s*\+([0-9.]+)%", text)
        sig_m = re.search(r"信号：\s*(.+?)(?:·v\d+|\n|$)", text)
        signal = (sig_m.group(1).strip() if sig_m else "").strip(" ·")
        sig_type = _classify_tg_signal(signal)
        funding = _f(fund_m.group(1)) / 100.0 if fund_m else None
        rsi = int(rsi_m.group(1)) if rsi_m else None
        off_bottom = _f(off_m.group(1)) if off_m else None
        block_reasons: list[str] = []
        if funding is not None and abs(funding) >= TG_FUNDING_MAX_ABS:
            block_reasons.append(f"TG：资金费率 {funding:.4f} 绝对值不小于 0.001")
        if rsi is not None and rsi >= TG_RSI_MAX:
            block_reasons.append(f"TG：RSI {rsi} 超买，不追高")
        if off_bottom is not None and off_bottom >= TG_OFF_BOTTOM_MAX:
            block_reasons.append(f"TG：已离底 +{off_bottom}% 不小于 35%，不追高")
        rec = {
            "symbol": symbol,
            "price": _f(price_m.group(1)) if price_m else None,
            "funding": funding,
            "rsi": rsi,
            "off_bottom_pct": off_bottom,
            "signal": signal,
            "signal_type": sig_type,
            "blocks_long": bool(block_reasons),
            "block_reasons": block_reasons,
        }
        # 页面按时间正序，去重时后出现的更新，保留每币最新一则。
        by_symbol[symbol] = rec
        if len(by_symbol) >= 50:
            break
    # 只要最近 TELEGRAM_MAX_POSTS 则帖子对应的币（按最后出现顺序取后 20 个币）。
    symbols = list(by_symbol.keys())[-TELEGRAM_MAX_POSTS:]
    by_symbol = {s: by_symbol[s] for s in symbols}
    out["by_symbol"] = by_symbol
    out["candidates"] = list(by_symbol.values())
    out["counts"]["posts_parsed"] = len(by_symbol)
    out["counts"]["symbols"] = len(by_symbol)
    for rec in by_symbol.values():
        st = rec["signal_type"]
        if st in out["counts"]:
            out["counts"][st] += 1
        if rec["blocks_long"]:
            out["blocked"].append(rec)
    out["ok"] = True
    return out


# ---------------------------------------------------------------- 信号源 2：币安 K 线（主）> OKX K 线 > Kraken OHLC（备）
# 最近一次 fetch_trend() 拉到的完整收盘价（内部缓存，不进 /signals 返回体），
# 供 webhook 校验时算近期摆动高低点用；与 /signals 用的是同一批 K 线。
_LAST_TREND_CLOSES: dict[str, dict[str, list[float]]] = {}


def fetch_trend() -> dict[str, Any]:
    """直调币安公开 K 线查 BTC/ETH/SOL/XRP/DOGE 的 1h/4h，算 BTC 是否配合。

    无需 Key、无 Node、无本地服务。优先级 v1.3.2：
    1) api.binance.com/api/v3/klines，2) data-api.binance.vision/api/v3/klines，
    3) OKX 公开 K 线，4) Kraken 公开 OHLC。按顺序逐个尝试，第一个
    成功即用，实际用的是哪一路写在 trend.endpoint_used 里。币安放第一
    是因为下单在币安，价格与币安一致；OKX/Kraken 是币安在 Render 上
    被地区限制（451 / 418）时的兜底。
    四路都失败才跳过这步、记入 error，不停服务；此时 btc_cooperates
    为 None，各币新单按保守规则不开。
    BTC 配合规则不变：1h 最近收盘价高于 20 根前收盘价，且 4h 最近
    收盘价不低于 20 根前收盘价。
    """
    out: dict[str, Any] = {
        "source": "trend-klines",
        "ok": False,
        "btc_cooperates": None,
        "btc": {},
        "eth": {},
        "sol": {},
        "xrp": {},
        "doge": {},
        "error": None,
    }

    # OKX instId / Kraken pair 对照；Kraken interval 以分钟计。
    _MAP = {
        "BTCUSDT": {"okx": "BTC-USDT", "kraken": "XBTUSD"},
        "ETHUSDT": {"okx": "ETH-USDT", "kraken": "ETHUSD"},
        "SOLUSDT": {"okx": "SOL-USDT", "kraken": "SOLUSD"},
        "XRPUSDT": {"okx": "XRP-USDT", "kraken": "XRPUSD"},
        "DOGEUSDT": {"okx": "DOGE-USDT", "kraken": "DOGEUSD"},
    }
    _BAR = {"1h": {"okx": "1H", "kraken": "60"},
            "4h": {"okx": "4H", "kraken": "240"}}

    def closes(symbol: str, interval: str) -> list[float]:
        # 按优先级逐个尝试：1) 币安 api.binance.com，2) 币安 vision，
        # 3) OKX，4) Kraken。第一个成功（>= 21 根收盘价）即返回，
        # 并把实际用的接口写进 out["endpoint_used"]。
        last_err: Optional[Exception] = None

        # 1) + 2) 币安两路：K 线已按时间正序，收盘价在每根第 5 列。
        for base_url, label in (
                (BINANCE_KLINES_URL, "币安"),
                (BINANCE_VISION_KLINES_URL, "币安 vision")):
            try:
                resp = requests.get(
                    base_url,
                    params={"symbol": symbol,
                            "interval": interval, "limit": 100},
                    timeout=15,
                )
                resp.raise_for_status()
                data = resp.json()
                if isinstance(data, list):
                    result = [_f(row[4]) for row in data
                              if isinstance(row, (list, tuple)) and len(row) >= 5]
                    result = [c for c in result if c is not None]
                    if len(result) >= 21:
                        out["endpoint_used"] = base_url
                        return result
                    last_err = ValueError(
                        f"{label} 返回 K 线不足 21 根（{len(result)} 根）")
                else:
                    last_err = ValueError(f"{label} 返回异常：{str(data)[:200]}")
            except Exception as e:
                last_err = e

        # 3) OKX：返回最新在前，倒序后按时间正序取收盘价（每根第 5 列）。
        try:
            resp = requests.get(
                OKX_CANDLES_URL,
                params={"instId": _MAP[symbol]["okx"],
                        "bar": _BAR[interval]["okx"], "limit": 100},
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict) and data.get("code") == "0" \
                    and isinstance(data.get("data"), list):
                result = [_f(row[4]) for row in reversed(data["data"])
                          if isinstance(row, (list, tuple)) and len(row) >= 5]
                result = [c for c in result if c is not None]
                if len(result) >= 21:
                    out["endpoint_used"] = OKX_CANDLES_URL
                    return result
                last_err = ValueError(
                    f"OKX 返回 K 线不足 21 根（{len(result)} 根）")
            else:
                last_err = ValueError(f"OKX 返回异常：{str(data)[:200]}")
        except Exception as e:
            last_err = e

        # 4) Kraken：返回已按时间正序，取最后 100 根收盘价（每根第 5 列）。
        try:
            resp = requests.get(
                KRAKEN_OHLC_URL,
                params={"pair": _MAP[symbol]["kraken"],
                        "interval": _BAR[interval]["kraken"]},
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict) and not data.get("error") \
                    and isinstance(data.get("result"), dict):
                rows = next((v for v in data["result"].values()
                             if isinstance(v, list)), [])
                result = [_f(row[4]) for row in rows[-100:]
                          if isinstance(row, (list, tuple)) and len(row) >= 5]
                result = [c for c in result if c is not None]
                if len(result) >= 21:
                    out["endpoint_used"] = KRAKEN_OHLC_URL
                    return result
                last_err = ValueError(
                    f"Kraken 返回 K 线不足 21 根（{len(result)} 根）")
            else:
                last_err = ValueError(f"Kraken 返回异常：{str(data)[:200]}")
        except Exception as e:
            last_err = e
        raise RuntimeError(f"四路 K 线都失败：{last_err}")

    try:
        for symbol, key in (("BTCUSDT", "btc"), ("ETHUSDT", "eth"),
                            ("SOLUSDT", "sol"), ("XRPUSDT", "xrp"),
                            ("DOGEUSDT", "doge")):
            h1_closes = closes(symbol, "1h")
            h4_closes = closes(symbol, "4h")
            _LAST_TREND_CLOSES[symbol] = {"1h": h1_closes, "4h": h4_closes}
            h1 = _trend_from_closes(h1_closes)
            h4 = _trend_from_closes(h4_closes)
            aligned = h1["up"] is not None and h4["up"] is not None and h1["up"] == h4["up"]
            out[key] = {
                "symbol": symbol,
                "h1": h1,
                "h4": h4,
                "trend_1h_up": h1["up"],
                "trend_4h_up": h4["up"],
                "aligned": aligned,
                "direction": (
                    "LONG" if (aligned and h1["up"])
                    else "SHORT" if (aligned and h1["up"] is False)
                    else None
                ),
            }
        btc = out["btc"]
        # BTC 配合 = 1h 最近收盘价高于 20 根前收盘价，且 4h 最近收盘价不低于 20 根前收盘价
        if btc["h1"]["up"] is not None and btc["h4"]["up"] is not None:
            h1_up = btc["h1"]["last"] > btc["h1"]["prev20"]
            h4_not_down = btc["h4"]["last"] >= btc["h4"]["prev20"]
            out["btc_cooperates"] = bool(h1_up and h4_not_down)
        out["ok"] = True
    except Exception as e:
        out["error"] = f"trend klines fetch failed: {e}"
    return out


# ---------------------------------------------------------------- 统一评分
def unify(trend: dict, tg: dict) -> dict[str, Any]:
    """把两路结果统一成一个格式，按共振打分排序（只剩五币趋势 + TG）。

    评分：过本源过滤 +50；每多一路来源 +30；TG 共振 +10；上限 100。
    可开单（eligible_to_open）要求：1h 与 4h 趋势同向，且 TG 拦截线未触发。
    TG 单独不产生开单信号：TG 派发做空只拦截多单，或在别路已判定
    同一币做空时算做空共振；观望类得 0 分。
    """
    tg_by_symbol = tg.get("by_symbol") or {}
    btc_ok = trend.get("btc_cooperates")
    unified: dict[str, dict[str, Any]] = {}

    def add(symbol: str, source: str, base: dict[str, Any], eligible: bool,
            score: int, reason: str) -> None:
        key = symbol.upper()
        if key not in unified:
            unified[key] = {
                "symbol": key,
                "sources": [],
                "direction": base.get("direction") or "LONG",
                "price": base.get("price"),
                "change24h": base.get("change24h"),
                "oi24h": base.get("oi24h"),
                "funding": base.get("funding"),
                "gates_pass": base.get("gates_pass"),
                "btc_cooperates": btc_ok,
                "score": 0,
                "eligible_to_open": True,
                "reason": "",
            }
        item = unified[key]
        if source in item["sources"]:
            return
        item["sources"].append(source)
        item["score"] += score
        if not eligible:
            item["eligible_to_open"] = False
        item["reason"] = (item["reason"] + "；" if item["reason"] else "") + reason
        for k in ("price", "change24h", "oi24h", "funding"):
            if item.get(k) is None and base.get(k) is not None:
                item[k] = base[k]

    for key in ("btc", "eth", "sol", "xrp", "doge"):
        t = trend.get(key) or {}
        if t.get("aligned") and t.get("direction"):
            sym = t["symbol"]
            # 做多要 BTC 配合：BTC 不配合（1h 涨、4h 跌）时，多单不列为可开，
            # 这条是 AlphaTrader 的老规则，对所有币种一视同仁；做空不受这条限制。
            # 注意：统一评分里拦住的只是“可开”标记，趋势方向本身仍会展示。
            eligible = True
            if t["direction"] == "LONG" and btc_ok is False:
                eligible = False
            add(sym, "trend-klines",
                {"direction": t["direction"],
                 "price": (t.get("h1") or {}).get("last")},
                eligible, 50,
                f"K 线：1h 与 4h 同向{t['direction']}，"
                "止损/止盈按摆动高低点定，RR >= 1:2 才开"
                + ("；BTC 不配合，做多不开单" if not eligible else ""))
    for item in unified.values():
            tg = tg_by_symbol.get(item["symbol"])
            if not tg:
                continue
            sig_type = tg.get("signal_type")
            # 1) 做空共振：只有当别路已为同一币判定出做空时，TG 派发做空才加分；
            #    否则它只是拦截多单，不触发做空。
            if sig_type == "distribution_short" and item.get("direction") == "SHORT":
                item["sources"].append("telegram")
                item["score"] += 10
                item["reason"] += "；TG共振：派发做空与趋势做空同向"
            elif sig_type == "distribution_short":
                # 拦截多单的理由由第 2 步的 block_reasons 统一写入，避免重复；
                # 这里只把可开单关掉，TG 单独不开空。
                item["eligible_to_open"] = False
            # 2) 做多拦截线：资金费率 / RSI / 已离底，任一触发即拦截多单。
            if tg.get("blocks_long") and item.get("direction") != "SHORT":
                item["eligible_to_open"] = False
                for r in tg.get("block_reasons") or []:
                    if r not in item["reason"]:
                        item["reason"] += f"；{r}"
            # 3) 共振 +10：TG 信号既不是派发做空、也不是观望类（观望 /
            #    空单失效·观望得 0 分）时，同一币在趋势信号列表里
            #    才加分。实际可加分的信号类型主要是“周期延续”。
            if sig_type not in ("distribution_short", "watch", "short_invalid_watch"):
                if not tg.get("blocks_long") and "trend-klines" in item["sources"]:
                    if "telegram" not in item["sources"]:
                        item["sources"].append("telegram")
                    item["score"] += 10
                    item["reason"] += f"；TG共振：{tg.get('signal') or ''}"
            elif sig_type in ("watch", "short_invalid_watch", "cycle_continuation"):
                # 观望类不加分、不拦截（除非上面第 2 步已拦截），只留一条记录。
                if sig_type != "cycle_continuation":
                    item["reason"] += f"；TG：{tg.get('signal') or '观望'}，无交易信号，得 0 分"
    for item in unified.values():
        if len(item["sources"]) >= 2:
            item["score"] += 30 * (len(item["sources"]) - 1)
        item["score"] = min(item["score"], 100)
    ranked = sorted(unified.values(), key=lambda x: (-x["score"], x["symbol"]))
    return {
        "unified": ranked,
        "eligible": [x for x in ranked if x["eligible_to_open"]],
        "blocked": [x for x in ranked if not x["eligible_to_open"]],
    }


# ---------------------------------------------------------------- 币安真实手续费读取（只读）
def _binance_commission_rate(symbol: str, use_cache: bool = True) -> dict[str, Any]:
    """读取账户在指定 USDT-M 合约上的真实 Maker/Taker 费率，缓存 5 分钟。"""
    symbol = str(symbol or "").upper().strip()
    if symbol not in LIVE_ALLOWLIST:
        raise ValueError("手续费读取目前只支持 BTCUSDT / ETHUSDT / SOLUSDT / XRPUSDT / DOGEUSDT")
    now = time.time()
    cached = _FEE_RATE_CACHE.get(symbol)
    if use_cache and cached and now - cached[0] < _FEE_CACHE_TTL_SECONDS:
        return {**cached[1], "cached": True}
    data = _binance_futures_signed_request(
        "GET", "/fapi/v1/commissionRate", {"symbol": symbol}
    )
    maker = float(data["makerCommissionRate"])
    taker = float(data["takerCommissionRate"])
    if not (math.isfinite(maker) and math.isfinite(taker)
            and 0 <= maker <= 0.1 and 0 <= taker <= 0.1):
        raise RuntimeError("币安返回的手续费率数值异常")
    result = {
        "symbol": symbol,
        "maker_rate": maker,
        "taker_rate": taker,
        "maker_percent": round(maker * 100, 6),
        "taker_percent": round(taker * 100, 6),
        "source": "Binance USDT-M account commissionRate",
        "actual": True,
        "cached": False,
        "retrieved_at_utc": _now_iso(),
    }
    _FEE_RATE_CACHE[symbol] = (now, result)
    return result


def _fee_estimate_for_notional(symbol: str, notional_usdt: float) -> dict[str, Any]:
    """估算市价吃单开仓+平仓手续费；不含资金费率、滑点和强平费用。"""
    try:
        rates = _binance_commission_rate(symbol)
        taker_rate = rates["taker_rate"]
        actual = True
        source = rates["source"]
    except Exception as exc:
        # 明确降级：绝不把 VIP0 参考值冒充成账户真实费率。
        taker_rate = BINANCE_VIP0_TAKER_RATE
        actual = False
        source = "VIP0 reference fallback; account rate unavailable"
        error = str(exc)[:300]
    else:
        error = None
    open_fee = notional_usdt * taker_rate
    close_fee = notional_usdt * taker_rate
    result = {
        "symbol": symbol,
        "notional_usdt": round(notional_usdt, 4),
        "assumed_order_type": "MARKET (Taker)",
        "taker_rate": taker_rate,
        "taker_percent": round(taker_rate * 100, 6),
        "open_fee_estimate_usdt": round(open_fee, 6),
        "close_fee_estimate_usdt": round(close_fee, 6),
        "round_trip_fee_estimate_usdt": round(open_fee + close_fee, 6),
        "actual_account_rate": actual,
        "fee_source": source,
        "excludes": ["funding", "slippage", "liquidation fees"],
    }
    if error:
        result["fallback_reason"] = error
    return result


def _check_fee_admin(x_admin_token: Optional[str]) -> Optional[JSONResponse]:
    admin_token = os.environ.get("NEXUS_ADMIN_TOKEN", "")
    if not admin_token:
        return JSONResponse(status_code=503, content={
            "ok": False, "reason": "请先在 Render 环境变量设置 NEXUS_ADMIN_TOKEN"
        })
    if not x_admin_token or not hmac.compare_digest(x_admin_token, admin_token):
        return JSONResponse(status_code=401, content={
            "ok": False, "reason": "管理令牌不正确"
        })
    return None


# ---------------------------------------------------------------- FastAPI
app = FastAPI(title="NEXUS QUANT", version="1.8.0")


@app.get("/fees")
def get_binance_fees(
    symbol: Optional[str] = None,
    x_admin_token: Optional[str] = Header(default=None),
) -> Any:
    """读取币安账户真实 Maker/Taker 费率。需要 X-Admin-Token。"""
    auth_error = _check_fee_admin(x_admin_token)
    if auth_error:
        return auth_error
    symbols = [symbol.upper().strip()] if symbol else ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT"]
    if any(item not in LIVE_ALLOWLIST for item in symbols):
        return JSONResponse(status_code=400, content={
            "ok": False, "reason": "symbol 只支持 BTCUSDT / ETHUSDT / SOLUSDT / XRPUSDT / DOGEUSDT"
        })
    results = {}
    for item in symbols:
        try:
            results[item] = _binance_commission_rate(item, use_cache=False)
        except Exception as exc:
            results[item] = {
                "symbol": item, "actual": False,
                "error": str(exc)[:300],
                "note": "未能读取账户真实费率；不要把 VIP0 参考值当作实际费率",
            }
    return {"ok": all(v.get("actual") for v in results.values()), "fees": results}


@app.get("/fees/trades")
def get_binance_user_trades(
    symbol: str,
    limit: int = 100,
    startTime: Optional[int] = None,
    endTime: Optional[int] = None,
    x_admin_token: Optional[str] = Header(default=None),
) -> Any:
    """读取币安真实成交及逐笔 commission；仅查询，不下单。"""
    auth_error = _check_fee_admin(x_admin_token)
    if auth_error:
        return auth_error
    symbol = str(symbol or "").upper().strip()
    if symbol not in LIVE_ALLOWLIST:
        return JSONResponse(status_code=400, content={
            "ok": False, "reason": "symbol 只支持 BTCUSDT / ETHUSDT / SOLUSDT / XRPUSDT / DOGEUSDT"
        })
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 100
    if not 1 <= limit <= 1000:
        return JSONResponse(status_code=400, content={
            "ok": False, "reason": "limit 必须在 1 至 1000 之间"
        })
    params: dict[str, Any] = {"symbol": symbol, "limit": limit}
    if startTime is not None:
        params["startTime"] = int(startTime)
    if endTime is not None:
        params["endTime"] = int(endTime)
    try:
        trades = _binance_futures_signed_request(
            "GET", "/fapi/v1/userTrades", params
        )
        if not isinstance(trades, list):
            raise RuntimeError("币安返回的成交数据格式异常")
        total_commission = sum(float(t.get("commission", 0) or 0)
                               for t in trades if t.get("commissionAsset") == "USDT")
        return {
            "ok": True, "symbol": symbol, "count": len(trades),
            "total_commission_usdt": round(total_commission, 8),
            "trades": trades,
            "note": "commission 为币安成交记录中的实际手续费；只查询，不下单",
        }
    except Exception as exc:
        return JSONResponse(status_code=502, content={
            "ok": False, "symbol": symbol, "error": str(exc)[:300]
        })





@app.get("/", response_class=HTMLResponse)
def dashboard() -> HTMLResponse:
    """NEXUS QUANT dashboard; data is loaded from the real API endpoints."""
    page = Path(__file__).with_name("dashboard.html")
    if not page.exists():
        return HTMLResponse("NEXUS dashboard file missing", status_code=500)
    return HTMLResponse(page.read_text(encoding="utf-8"))


@app.get("/settings")
def get_settings() -> dict[str, Any]:
    live = _live_trading_status()
    return {
        "ai_capital_usdt": round(_AI_CAPITAL_USDT, 4),
        "risk_per_trade": RISK_PER_TRADE,
        "risk_budget_usdt": round(_AI_CAPITAL_USDT * RISK_PER_TRADE, 4),
        "max_leverage": MAX_LEVERAGE,
        "max_open_positions": 1,
        "mode": "LIVE" if live["live_trading"] else "PAPER",
        "live_trading": live["live_trading"],
        "live_trading_reason": live["reason"],
        "settings_persistence_note": "Render 重启后保留设置需要将 NEXUS_SETTINGS_PATH 指向持久磁盘；否则可通过 AI_CAPITAL_USDT 环境变量设定部署默认值。",
    }


@app.post("/settings")
def update_settings(payload: dict = Body(...), x_admin_token: Optional[str] = Header(default=None)) -> dict[str, Any]:
    """Change AI capital allocation. Protected by NEXUS_ADMIN_TOKEN."""
    admin_token = os.environ.get("NEXUS_ADMIN_TOKEN", "")
    if not admin_token:
        return JSONResponse(status_code=503, content={
            "ok": False,
            "reason": "设置接口尚未启用。请先在 Render 环境变量设置 NEXUS_ADMIN_TOKEN。"
        })
    if not x_admin_token or not hmac.compare_digest(x_admin_token, admin_token):
        return JSONResponse(status_code=401, content={"ok": False, "reason": "管理令牌不正确"})
    try:
        value = float((payload or {}).get("ai_capital_usdt"))
    except (TypeError, ValueError):
        value = 0
    if not math.isfinite(value) or not 0.01 <= value <= 100000:
        return JSONResponse(status_code=400, content={
            "ok": False, "reason": "AI 可用资金必须在 0.01 至 100000 USDT 之间"
        })
    global _AI_CAPITAL_USDT
    _AI_CAPITAL_USDT = round(value, 4)
    try:
        AI_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = AI_SETTINGS_PATH.with_suffix(AI_SETTINGS_PATH.suffix + ".tmp")
        tmp.write_text(json.dumps({"ai_capital_usdt": _AI_CAPITAL_USDT,
                                   "updated_at": _now_iso()}, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(AI_SETTINGS_PATH)
        persisted = True
        persistence_error = None
    except OSError as exc:
        persisted = False
        persistence_error = str(exc)
    return {
        "ok": True,
        "ai_capital_usdt": _AI_CAPITAL_USDT,
        "risk_per_trade": RISK_PER_TRADE,
        "risk_budget_usdt": round(_AI_CAPITAL_USDT * RISK_PER_TRADE, 4),
        "persisted": persisted,
        "persistence_error": persistence_error,
        "note": "该额度是 AI 授权上限，不代表币安账户真实余额。实盘前必须再校验交易所可用余额。"
    }


@app.get("/health")
def health() -> dict[str, Any]:
    live = _live_trading_status()
    return {
        "status": "ok",
        "service": "render-signal-service",
        "version": "1.8.0",
        "ai_capital_usdt": round(_AI_CAPITAL_USDT, 4),
        "ai_risk_budget_usdt": round(_AI_CAPITAL_USDT * RISK_PER_TRADE, 4),
        "paper_only": live["paper_only"],
        "live_trading": live["live_trading"],
        "live_trading_hard_locked": live.get("live_trading_hard_locked", True),
        "live_trading_requested": live["live_trading_requested"],
        "dry_run": live["dry_run"],
        "binance_keys_present": live["binance_keys_present"],
        "live_trading_reason": live["reason"],
        "no_real_trading": not live["live_trading"],
        "no_binance_keys": not bool(os.environ.get("BINANCE_API_KEY")),
        "time_utc": _now_iso(),
    }


@app.get("/signals")
def signals() -> dict[str, Any]:
    """实时跑两路检查，返回统一信号列表。默认只读信号，不下单。"""
    started = time.time()
    trend = fetch_trend()
    tg = fetch_telegram()
    result = unify(trend, tg)
    live = _live_trading_status()
    errors = [
        f"{s['source']}: {s['error']}"
        for s in (trend, tg) if s.get("error")
    ]
    skipped = [
        s["source"] for s in (trend, tg) if s.get("skipped")
    ]
    resp: dict[str, Any] = {
        "generated_at_utc": _now_iso(),
        "ai_capital_usdt": round(_AI_CAPITAL_USDT, 4),
        "ai_risk_budget_usdt": round(_AI_CAPITAL_USDT * RISK_PER_TRADE, 4),
        "btc_cooperates": trend.get("btc_cooperates"),
        "trend": {"btc": trend.get("btc"), "eth": trend.get("eth"),
                  "sol": trend.get("sol"), "xrp": trend.get("xrp"),
                  "doge": trend.get("doge"),
                  "endpoint_used": trend.get("endpoint_used")},
        "counts": {
            "telegram": tg.get("counts"),
            "telegram_symbols": len(tg.get("candidates", [])),
            "telegram_blocked_long": len(tg.get("blocked", [])),
            "unified": len(result["unified"]),
            "eligible_to_open": len(result["eligible"]),
            "blocked": len(result["blocked"]),
        },
        "telegram": {"channel": tg.get("channel"),
                     "candidates": tg.get("candidates"),
                     "blocked": tg.get("blocked")},
        "webhook": {"source": "trend-workbench-direct",
                    "candidates": list(_WEBHOOK_CANDIDATES),
                    "count": len(_WEBHOOK_CANDIDATES)},
        "unified": result["unified"],
        "eligible_to_open": result["eligible"],
        "blocked": result["blocked"],
        "sources_ok": {
            "telegram": tg.get("ok"),
            "trend_binance_klines": trend.get("ok"),
        },
        "skipped": skipped,
        "errors": errors,
        "live_trading": live["live_trading"],
        "paper_only": live["paper_only"],
        "rules": {
            "risk_per_trade": "本金的 1%",
            "max_open_positions": 1,
            "trend": "BTC/ETH/SOL/XRP/DOGE 趋势单：1h 与 4h 同向、价格突破近期高/低点、止损/止盈按摆动高低点定，RR >= 1:2，可加杠杆（杠杆只是按风险倒推的倍数），TP1 卖一半，TP2 全平；做多要求 BTC 配合",
            "telegram": "只做过滤/否决和共振，不单独触发开单；观望得 0 分，派发做空拦截多单",
            "paper_only": live["paper_only"],
        },
        "elapsed_seconds": round(time.time() - started, 2),
    }
    return resp


@app.get("/paper")
def paper() -> dict[str, Any]:
    """v1.8.0 persistent SQLite paper ledger."""
    try:
        return _paper_snapshot()
    except Exception as exc:
        return {"exists": False, "has_position": False, "mode": "paper",
                "error": str(exc), "note": "模拟账本读取失败，请检查 Persistent Disk"}


@app.post("/paper/engine/run")
def paper_engine_run(x_paper_engine_token: Optional[str] = Header(default=None)) -> dict[str, Any]:
    """Worker-only endpoint; authenticated with PAPER_ENGINE_TOKEN."""
    token=os.environ.get("PAPER_ENGINE_TOKEN", "")
    if not token:
        return JSONResponse(status_code=503, content={"ok":False,"reason":"PAPER_ENGINE_TOKEN 未配置"})
    if not x_paper_engine_token or not hmac.compare_digest(x_paper_engine_token,token):
        return JSONResponse(status_code=401, content={"ok":False,"reason":"Worker token 不正确"})
    try:
        return _paper_engine_cycle()
    except Exception as exc:
        return JSONResponse(status_code=500, content={"ok":False,"reason":f"模拟引擎周期失败：{type(exc).__name__}: {exc}"})


# ---------------------------------------------------------------- Webhook：本地 Trend Workbench 直推（v1.5.0）
def _webhook_secret() -> Optional[str]:
    """读 SIGNAL_WEBHOOK_SECRET；未设返回 None（端点关闭）。"""
    v = os.environ.get("SIGNAL_WEBHOOK_SECRET")
    return v if v else None


def _check_webhook_auth(request: Request) -> Optional[dict[str, Any]]:
    """校验 webhook 认证。返回 None 表示通过，否则返回要直接返回的错误体
    （含 HTTP 状态码）。密钥比较用 hmac.compare_digest，防时序攻击。
    接受请求头 X-Webhook-Secret，或 Authorization: Bearer <secret>。
    """
    secret = _webhook_secret()
    if not secret:
        return {"status_code": 503, "detail": "webhook 未开启：服务端未设置 "
                "SIGNAL_WEBHOOK_SECRET，端点已关闭"}
    presented = request.headers.get("x-webhook-secret") or ""
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        presented = auth[7:].strip()
    if not presented or not hmac.compare_digest(presented, secret):
        return {"status_code": 401, "detail": "webhook 认证失败：密钥不对或未提供"}
    return None


def _parse_webhook_ts(raw: Any) -> Optional[datetime]:
    """解析 ISO 时间戳；解析失败返回 None。接受末尾 Z。"""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _swing_levels(symbol: str, direction: str, entry: float) -> dict[str, Any]:
    """按近期摆动高低点算止损/止盈（用 fetch_trend 同一批 1h K 线）。

    做多：止损 = 最近 20 根已收盘 K 线的最低收盘价（摆动低点）；
    做空：止损 = 最近 20 根已收盘 K 线的最高收盘价（摆动高点）。
    止盈按风险倍数定：TP1 = 1R，TP2 = 2R，RR 恒为 1:2。
    止损价无效（做多止损 >= 入场价、做空止损 <= 入场价）时返回 ok=False。
    """
    closes = (_LAST_TREND_CLOSES.get(symbol) or {}).get("1h") or []
    if len(closes) < 21:
        return {"ok": False, "reason": "K 线不足 21 根，算不出摆动高低点"}
    window = closes[-21:-1]  # 最近 20 根已收盘 K 线（不含最新一根）
    if direction == "LONG":
        stop = min(window)
        if stop >= entry:
            return {"ok": False,
                    "reason": f"摆动低点止损 {stop} 不低于入场价 {entry}，"
                              "算不出有效止损"}
        risk = entry - stop
        return {"ok": True, "stop": stop, "tp1": entry + risk,
                "tp2": entry + 2 * risk, "reward_risk": 2.0,
                "swing_window_bars": len(window)}
    stop = max(window)
    if stop <= entry:
        return {"ok": False,
                "reason": f"摆动高点止损 {stop} 不高于入场价 {entry}，"
                          "算不出有效止损"}
    risk = stop - entry
    return {"ok": True, "stop": stop, "tp1": entry - risk,
            "tp2": entry - 2 * risk, "reward_risk": 2.0,
            "swing_window_bars": len(window)}


def _validate_webhook_signal(payload: dict[str, Any], trend: dict[str, Any]) -> dict[str, Any]:
    """校验一条 webhook 信号，算出止损/止盈和仓位预览。

    返回 ok=True 时带 order_payload（可直接喂给 _build_order_preview /
    execute_live_order）；ok=False 时带 reason，说明哪条守卫拦住了。
    守卫顺序：字段与方向 → 时间戳新鲜度 → 趋势配合/同向 → 价格贴近市价
    → 摆动止损/止盈与 RR → 仓位与杠杆（复用 _build_order_preview 的校验）。
    """
    symbol = str(payload.get("symbol") or "").strip().upper()
    direction = str(payload.get("direction") or "").strip().upper()
    if direction not in ("LONG", "SHORT"):
        return {"ok": False, "reason": f"direction 只能是 long/short，收到 {direction}"}
    entry = _f(payload.get("price"))
    if entry is None or entry <= 0:
        return {"ok": False, "reason": "price 必须是大 0 的数字"}
    if _OPEN_LIVE_POSITIONS:
        return {"ok": False,
                "reason": f"已有 1 个实盘仓在持仓中（{list(_OPEN_LIVE_POSITIONS)}），"
                          "最多只持 1 仓，不开新单"}
    key = _TREND_KEY.get(symbol, "btc")
    t = trend.get(key) or {}
    if trend.get("btc_cooperates") is None:
        return {"ok": False, "reason": "趋势 K 线拉取失败，BTC 趋势未知，保守不开单"}
    if direction == "LONG" and trend.get("btc_cooperates") is not True:
        return {"ok": False,
                "reason": "BTC 不配合（1h 涨、4h 跌，趋势不对齐），做多不开单"}
    if direction == "SHORT" and not (t.get("aligned") and t.get("direction") == "SHORT"):
        return {"ok": False,
                "reason": f"{symbol} 趋势未同向做空（1h/4h 不同向或不是向下），"
                          "做空不开单"}
    if direction == "LONG" and not (t.get("aligned") and t.get("direction") == "LONG"):
        return {"ok": False,
                "reason": f"{symbol} 趋势未同向做多（1h/4h 不同向或不是向上），"
                          "做多不开单"}
    last_close = (t.get("h1") or {}).get("last")
    if last_close and abs(entry - last_close) / last_close > 0.02:
        return {"ok": False,
                "reason": f"信号价 {entry} 与市价 {last_close} 偏离超过 2%，"
                          "可能是过期或错误信号，不开单"}
    swing = _swing_levels(symbol, direction, entry)
    if not swing.get("ok"):
        return {"ok": False, "reason": swing.get("reason")}
    order_payload = {
        "symbol": symbol, "side": direction, "entry": entry,
        "stop": swing["stop"], "tp1": swing["tp1"], "tp2": swing["tp2"],
        "equity_usdt": _f(payload.get("equity_usdt"), _AI_CAPITAL_USDT),
    }
    preview = _build_order_preview(order_payload)
    if not preview.get("ok"):
        return {"ok": False, "reason": preview.get("reason")}
    fee_estimate = _fee_estimate_for_notional(
        symbol, float(preview["notional_usdt"])
    )
    return {"ok": True, "preview": preview, "swing": swing,
            "fee_estimate_usdt": fee_estimate["round_trip_fee_estimate_usdt"],
            "fee_estimate": fee_estimate,
            "order_payload": order_payload}


# ---------------------------------------------------------------- 下单端点（v1.4.0，默认只演练）
@app.post("/trade/dry-run")
def trade_dry_run(payload: dict = Body(...)) -> dict[str, Any]:
    """演练下单：只算预览，不发任何请求、不记仓、不碰币安。

    入参：symbol、side（LONG/SHORT）、entry、stop、tp1、tp2、
    equity_usdt（默认 5.0）。返回按 5U 规则算出的数量、名义价值、
    杠杆、RR，或拒绝原因。非白名单币直接返回 paper_only。
    """
    preview = _build_order_preview(payload or {})
    return {"dry_run": True, "executed": False, "sent_to_binance": False,
            "live_trading": _live_trading_status()["live_trading"],
            "preview": preview if preview.get("ok") else None,
            "reason": preview.get("reason") if not preview.get("ok")
                      else "演练通过：只返回预览，未发给币安，未记仓",
            **({"ok": preview["ok"]} if not preview.get("ok") else {})}


@app.post("/trade/live")
def trade_live(payload: dict = Body(...),
               x_trade_confirmation_token: Optional[str] = Header(default=None)) -> dict[str, Any]:
    """实盘下单入口：默认被挡住。

    只有同时满足才真发单：LIVE_TRADING=true 且 DRY_RUN=false 且
    币安 Key 齐全，且入参里明确传了信号确认——做多需
    btc_cooperates=true 且 eligible_to_open=true；做空需
    short_trend_aligned=true 且 eligible_to_open=true。
    缺确认、缺开关、缺 Key、DRY_RUN=true 时一律只返回预览/拒绝，
    绝不发单。非白名单币永远只记模拟。
    """
    payload = payload or {}
    confirm_token = os.environ.get("NEXUS_TRADE_CONFIRMATION_TOKEN", "")
    if not confirm_token or not x_trade_confirmation_token or not hmac.compare_digest(
            x_trade_confirmation_token, confirm_token):
        return {"executed": False, "dry_run": _dry_run_enabled(),
                "sent_to_binance": False,
                "reason": "实盘确认凭证未配置或不正确；真实下单接口保持锁定。"}
    side = str(payload.get("side") or "LONG").strip().upper()
    if payload.get("manual_confirmation") is not True:
        return {"executed": False, "dry_run": _dry_run_enabled(),
                "sent_to_binance": False,
                "reason": "缺少人工确认：实盘订单必须由用户明确提交 manual_confirmation=true，自动信号不能直接触发实盘。"}
    if payload.get("eligible_to_open") is not True:
        return {"executed": False, "dry_run": _dry_run_enabled(),
                "sent_to_binance": False,
                "reason": "缺少信号确认：需传 eligible_to_open=true（统一信号里"
                          "该币可开单），否则不开实盘单"}
    if side in ("LONG", "BUY") and payload.get("btc_cooperates") is not True:
        return {"executed": False, "dry_run": _dry_run_enabled(),
                "sent_to_binance": False,
                "reason": "做多需 BTC 配合（btc_cooperates=true），否则不开实盘单"}
    if side in ("SHORT", "SELL") and payload.get("short_trend_aligned") is not True:
        return {"executed": False, "dry_run": _dry_run_enabled(),
                "sent_to_binance": False,
                "reason": "做空需趋势同向确认（short_trend_aligned=true），"
                          "否则不开实盘单"}
    return execute_live_order(payload)


# ---------------------------------------------------------------- Webhook 端点（v1.5.0）
@app.post("/webhook/signal")
def webhook_signal(request: Request, payload: dict = Body(...)) -> dict[str, Any]:
    """本地 Trend Workbench 直推信号入口（v1.5.0，不经 Telegram 中转）。

    认证：请求头 X-Webhook-Secret 或 Authorization: Bearer <secret>，
    密钥是 Render 环境变量 SIGNAL_WEBHOOK_SECRET；未设则端点关闭（503），
    密钥不对则 401。密钥绝不进日志、绝不进返回值。
    入参：symbol（仅 BTCUSDT/ETHUSDT/SOLUSDT/XRPUSDT/DOGEUSDT）、direction（long/short）、
    price（数字）、source（须为 trend-workbench）、ts（ISO 时间戳，
    超过 5 分钟视为过期）、id（唯一信号 id，1 小时内重复只记一次）。
    校验通过后按摆动高低点算止损/止盈（TP1=1R、TP2=2R），再走同一套
    守卫：BTC 不配合做多不开、趋势不同向不开、RR < 1:2 不开、
    名义价值 < 5 USDT 不开、杠杆 > 5x 不开、已有 1 个实盘仓不开。
    默认（LIVE_TRADING=false 或 DRY_RUN=true）只记纸面候选，不发真单；
    实盘开启时才走已有的 execute_live_order()，不另开下单路径。
    """
    auth_err = _check_webhook_auth(request)
    if auth_err is not None:
        status_code = auth_err.pop("status_code")
        return JSONResponse(status_code=status_code,
                            content={**auth_err, "accepted": False,
                                     "status_code": status_code})
    payload = payload or {}
    symbol = str(payload.get("symbol") or "").strip().upper()
    if symbol not in WEBHOOK_ALLOWLIST:
        return JSONResponse(status_code=400,
                            content={"accepted": False, "status_code": 400,
                                     "reason": f"symbol 只接受 BTCUSDT/ETHUSDT/SOLUSDT/XRPUSDT/DOGEUSDT，收到 {symbol or '空'}"
                                               "（Meme 币不在币安合约上线，下不了单）"})
    if str(payload.get("source") or "").strip() != "trend-workbench":
        return JSONResponse(status_code=400,
                            content={"accepted": False, "status_code": 400,
                                     "reason": "source 须为 trend-workbench，只接受本地工作台直推"})
    signal_id = str(payload.get("id") or "").strip()
    if not signal_id:
        return JSONResponse(status_code=400,
                            content={"accepted": False, "status_code": 400,
                                     "reason": "缺少 id：每条信号须带唯一 id，用于 1 小时内去重"})
    _paper_init()
    with _paper_connect() as conn:
        persisted_seen = conn.execute("SELECT status,reason FROM paper_signals WHERE signal_id=?", (signal_id,)).fetchone()
    if persisted_seen:
        return {"accepted": True, "duplicate": True, "status_code": 200,
                "symbol": symbol, "signal_id": signal_id,
                "paper_status": persisted_seen["status"],
                "reason": "数据库已存在该 signal_id，不重复开仓"}
    now = time.time()
    seen_at = _WEBHOOK_SEEN_IDS.get(signal_id)
    if seen_at is not None and now - seen_at < WEBHOOK_DEDUP_SECONDS:
        return {"accepted": True, "duplicate": True, "status_code": 200,
                "symbol": symbol, "signal_id": signal_id,
                "reason": "1 小时内已收到同一 id 的信号，重复推送，不重新下单"}
    ts = _parse_webhook_ts(payload.get("ts"))
    if ts is None:
        return JSONResponse(status_code=400,
                            content={"accepted": False, "status_code": 400,
                                     "reason": "ts 须为 ISO 时间戳（如 2026-12-07T11:40:00Z）"})
    age = abs((datetime.now(timezone.utc) - ts).total_seconds())
    if age > WEBHOOK_MAX_AGE_SECONDS:
        return JSONResponse(status_code=400,
                            content={"accepted": False, "status_code": 400,
                                     "reason": f"信号时间戳已过期 {age:.0f} 秒（超过 5 分钟），不开单"})
    # 先完成行情校验，再登记去重。若行情接口临时异常导致请求 5xx，
    # 本地发送器可以安全重试，不会被“提前记为已收到”永久吞掉。
    trend = fetch_trend()
    check = _validate_webhook_signal(payload, trend)
    _WEBHOOK_SEEN_IDS[signal_id] = now
    # 清掉 1 小时以上的去重记录，避免内存一直涨。
    for old_id in [k for k, v in _WEBHOOK_SEEN_IDS.items()
                   if now - v >= WEBHOOK_DEDUP_SECONDS]:
        _WEBHOOK_SEEN_IDS.pop(old_id, None)
    if not check.get("ok"):
        return {"accepted": False, "status_code": 200, "symbol": symbol,
                "signal_id": signal_id, "direction": str(payload.get("direction") or "").upper(),
                "reason": check.get("reason"),
                "btc_cooperates": trend.get("btc_cooperates")}
    preview = check["preview"]
    record = {
        "signal_id": signal_id, "symbol": symbol,
        "direction": preview["side"], "source": "trend-workbench",
        "entry": preview["entry"], "stop": preview["stop"],
        "tp1": preview["tp1"], "tp2": preview["tp2"],
        "reward_risk": preview["reward_risk"],
        "risk_usdt": preview["risk_usdt"],
        "nominal_usdt": preview["nominal_usdt"],
        "notional_usdt": preview["notional_usdt"],
        "quantity": preview["quantity"],
        "leverage": preview["leverage"],
        "fee_estimate_usdt": check["fee_estimate_usdt"],
        "fee_estimate": check.get("fee_estimate"),
        "btc_cooperates": trend.get("btc_cooperates"),
        "received_at_utc": _now_iso(),
    }
    live = _live_trading_status()
    if not live["live_trading"]:
        paper_result = _paper_open_from_webhook(record, preview)
        _WEBHOOK_CANDIDATES.append({**record, "mode": "paper",
                                    "paper_opened": paper_result.get("opened"),
                                    "paper_reason": paper_result.get("reason")})
        del _WEBHOOK_CANDIDATES[:-20]
        return {"accepted": True, "duplicate": False, "status_code": 200,
                "mode": "paper", "sent_to_binance": False,
                "executed": bool(paper_result.get("opened")),
                "paper_trade_opened": bool(paper_result.get("opened")),
                "paper_result": paper_result,
                "reason": ("模拟仓已创建，未发送币安订单" if paper_result.get("opened")
                           else f"信号已接收但未开模拟仓：{paper_result.get('reason')}"),
                **record}
    # 即使部署环境误开启实盘，自动 webhook 也只生成待人工审核的订单预览，
    # 不允许外部信号绕过用户确认直接下单。
    order_payload = {**check["order_payload"],
                     "btc_cooperates": trend.get("btc_cooperates"),
                     "eligible_to_open": True,
                     "short_trend_aligned":
                         bool((trend.get(_TREND_KEY.get(symbol, "btc")) or {})
                              .get("aligned") and
                              (trend.get(_TREND_KEY.get(symbol, "btc")) or {})
                              .get("direction") == "SHORT")}
    _WEBHOOK_CANDIDATES.append({**record, "mode": "awaiting_manual_confirmation",
                                "executed": False})
    del _WEBHOOK_CANDIDATES[:-20]
    return {"accepted": True, "duplicate": False, "status_code": 200,
            "mode": "awaiting_manual_confirmation", "sent_to_binance": False,
            "executed": False,
            "reason": "信号已通过风控并生成预览，但 webhook 不会自动实盘下单；必须由用户单独人工确认。",
            "order_preview": order_payload, **record}
