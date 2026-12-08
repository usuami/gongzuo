#!/usr/bin/env python3
"""
render-signal-service — OKX 优先全 USDT 永续模拟交易（v1.8.2）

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
  - Python  only，无 Node、无 Trend Workbench 服务、无子进程、仅一个模拟仓引擎后台线程、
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
import market_router
import backtest as paper_backtest
from fastapi import Body, FastAPI, Header, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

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
_LIVE_ENABLED = _env_bool("LIVE_TRADING", False) if "_env_bool" in globals() else \
    os.environ.get("LIVE_TRADING", "").strip().lower() in ("1", "true", "yes", "on")
try:
    _saved_live = json.loads(AI_SETTINGS_PATH.read_text(encoding="utf-8")).get("live_enabled")
    if isinstance(_saved_live, bool):
        _LIVE_ENABLED = _saved_live
except (OSError, ValueError):
    pass


def _save_settings() -> bool:
    try:
        AI_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        AI_SETTINGS_PATH.write_text(json.dumps({"ai_capital_usdt": _AI_CAPITAL_USDT,
                                                "live_enabled": _LIVE_ENABLED}), encoding="utf-8")
        return True
    except OSError:
        return False


def _admin_token() -> str:
    return os.environ.get("NEXUS_ADMIN_TOKEN") or os.environ.get("ADMIN_TOKEN") or ""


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
MAX_LEVERAGE = 20  # 用户确认：模拟交易杠杆上限 20x；仓位仍由止损风险预算决定
RISK_PER_TRADE = 0.04  # 单笔止损风险预算 = 权益的 4%
MAX_OPEN_POSITIONS = 5  # 最多同时持仓 5 个
MAX_PORTFOLIO_RISK = 0.12  # 平衡风格：所有未平仓初始止损风险合计不超过权益 12%
PAPER_BACKTEST_APPROVED = os.environ.get("PAPER_BACKTEST_APPROVED", "").strip().lower() in ("1", "true", "yes", "on")
PAPER_AUTO_OPEN_ENABLED = os.environ.get("PAPER_AUTO_OPEN_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")
# 本进程内已开实盘仓（单 worker 内存记录，最多 1 个）。服务重启即清空，
# 不是持久账本；真正的持仓以币安账户为准，下单前仍会再次校验。
_OPEN_LIVE_POSITIONS: dict[str, dict[str, Any]] = {}

# ---------------------------------------------------------------- Webhook（v1.5.0）
# 本地 Trend Workbench 直推信号给 Render，不再经过 Telegram 中转下单。
# 认证：环境变量 SIGNAL_WEBHOOK_SECRET，请求头 X-Webhook-Secret 或
# Authorization: Bearer <secret>，用 hmac.compare_digest 常量时间比较。
# 未设该环境变量时端点直接关闭（503），绝不接受无密钥推送。
# 密钥只从环境变量读，绝不写进代码、仓库、日志；日志里只记信号 id 和币种。
WEBHOOK_ALLOWLIST: set[str] = set()  # 动态以 OKX 在线 USDT 线性 SWAP 合约列表为准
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
PAPER_DB_PATH = os.environ.get("PAPER_DB_PATH", "/tmp/paper-trading.sqlite3")
PAPER_MAX_OPEN_POSITIONS = MAX_OPEN_POSITIONS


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
    """仅模拟开仓；回测未通过/未人工批准时保持关闭。"""
    _paper_init()
    with _paper_connect() as conn:
        if conn.execute("SELECT 1 FROM paper_signals WHERE signal_id=?", (record["signal_id"],)).fetchone():
            return {"opened": False, "reason": "signal_id 已存在，持久化去重"}
        if not PAPER_BACKTEST_APPROVED or not PAPER_AUTO_OPEN_ENABLED:
            reason = "模拟自动开仓尚未启用：请先完成 OKX 历史回测，并在确认报告后设置 PAPER_BACKTEST_APPROVED=true、PAPER_AUTO_OPEN_ENABLED=true"
            conn.execute("INSERT INTO paper_signals VALUES(?,?,?,?,?,?,?)", (
                record["signal_id"], record["symbol"], record["direction"],
                json.dumps(record, ensure_ascii=False), "rejected", reason, _now_iso()))
            _paper_event(conn, record["signal_id"], "REJECTED", {"reason": reason})
            conn.commit()
            return {"opened": False, "reason": reason}
        open_rows = conn.execute("SELECT symbol,preview_json FROM paper_positions WHERE status='OPEN'").fetchall()
        if len(open_rows) >= MAX_OPEN_POSITIONS:
            reason = f"达到最多 {MAX_OPEN_POSITIONS} 个同时持仓"
        elif any(r["symbol"] == record["symbol"] for r in open_rows):
            reason = f"{record['symbol']} 已有未平仓仓位，不重复开仓"
        else:
            current_risk = 0.0
            for row in open_rows:
                try: current_risk += float(json.loads(row["preview_json"] or "{}").get("risk_usdt", 0))
                except (ValueError, TypeError): pass
            new_risk = float(preview.get("risk_usdt") or 0)
            cap = min(_AI_CAPITAL_USDT, float(preview.get("equity_usdt") or _AI_CAPITAL_USDT)) * MAX_PORTFOLIO_RISK
            if current_risk + new_risk > cap + 1e-9:
                reason = f"组合风险预算超限：已有 {current_risk:.4f}U + 新仓 {new_risk:.4f}U > 上限 {cap:.4f}U"
            else:
                reason = ""
        if reason:
            conn.execute("INSERT INTO paper_signals VALUES(?,?,?,?,?,?,?)", (
                record["signal_id"], record["symbol"], record["direction"],
                json.dumps(record, ensure_ascii=False), "rejected", reason, _now_iso()))
            _paper_event(conn, record["signal_id"], "REJECTED", {"reason": reason})
            conn.commit()
            return {"opened": False, "reason": reason}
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
        _paper_event(conn, record["signal_id"], "OPENED", {"symbol": record["symbol"], "side": record["direction"], "entry": preview["entry"], "quantity": preview["quantity"], "stop": preview["stop"], "tp1": preview["tp1"], "tp2": preview["tp2"], "risk_usdt": preview.get("risk_usdt"), "leverage": preview.get("leverage")})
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
    """Close-based OKX paper position manager. It never sends live orders."""
    _paper_init()
    prices = {}; actions=[]; trend_errors=[]
    with _paper_connect() as conn:
        rows=conn.execute("SELECT * FROM paper_positions WHERE status='OPEN'").fetchall()
        for pos in rows:
            try:
                price=float(market_router.routed_candles(pos["symbol"],"1h",30)[-1]["close"])
                prices[pos["symbol"]]=price
            except Exception as exc:
                trend_errors.append(f"{pos['symbol']}: {exc}"); price=None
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
                try:
                    preview_data=json.loads(pos["preview_json"] or "{}")
                    tp1_base_qty=float(preview_data.get("tp1_quantity") or (float(pos["quantity"])/2.0))
                except (ValueError, TypeError):
                    tp1_base_qty=float(pos["quantity"])/2.0
                qty=min(float(pos["remaining_qty"]),tp1_base_qty)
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
    return {"ok":True,"mode":"paper","prices":prices,"actions":actions,"source_ok":not trend_errors,"source_error":"; ".join(trend_errors) or None,"checked_at":_now_iso()}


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


def _okx_creds() -> tuple[str, str, str]:
    return (os.environ.get("OKX_API_KEY", ""), os.environ.get("OKX_API_SECRET", ""),
            os.environ.get("OKX_API_PASSPHRASE", ""))


def _live_trading_status() -> dict[str, Any]:
    """本项目版本硬锁实盘；不论环境变量或 API Key 如何设置，都只允许纸面交易。"""
    return {"exchange": "OKX", "live_trading_requested": _LIVE_ENABLED,
            "dry_run": True, "okx_demo": False, "live_trading_hard_locked": True,
            "live_trading": False, "paper_only": True,
            "reason": "当前版本实盘交易硬锁，所有交易仅写入模拟账本"}


def _round_down_qty(qty: float, step: float) -> float:
    return math.floor(qty / step) * step


def _build_order_preview(payload: dict[str, Any]) -> dict[str, Any]:
    """按 OKX USDT 线性永续合约规则计算纸面仓位；quantity 统一为基础币数量。"""
    symbol = market_router.normalize_symbol(payload.get("symbol"))
    try:
        rules = market_router.instrument_size_rules(symbol)
    except Exception as exc:
        return {"ok": False, "paper_only": True, "executed": False,
                "symbol": symbol or None, "reason": f"OKX 合约规则不可用，拒绝开仓：{exc}"}
    side_raw = str(payload.get("side") or "LONG").strip().upper()
    if side_raw in ("LONG", "BUY"): side, binance_side = "LONG", "BUY"
    elif side_raw in ("SHORT", "SELL"): side, binance_side = "SHORT", "SELL"
    else: return {"ok": False, "paper_only": True, "symbol": symbol, "reason": "side 只能是 LONG/SHORT"}
    entry, stop, tp1, tp2 = (_f(payload.get(k)) for k in ("entry", "stop", "tp1", "tp2"))
    eq_req = _f(payload.get("equity_usdt"), _AI_CAPITAL_USDT)
    equity = min(eq_req, _AI_CAPITAL_USDT) if eq_req and eq_req > 0 else None
    if any(v is None or v <= 0 for v in (entry, stop, tp1, tp2, equity)):
        return {"ok": False, "paper_only": True, "symbol": symbol, "reason": "entry/stop/tp1/tp2/equity_usdt 必须都是大于 0 的数字"}
    if side == "LONG" and not stop < entry < tp1 < tp2:
        return {"ok": False, "paper_only": True, "symbol": symbol, "reason": "做多要求 stop < entry < tp1 < tp2"}
    if side == "SHORT" and not stop > entry > tp1 > tp2:
        return {"ok": False, "paper_only": True, "symbol": symbol, "reason": "做空要求 stop > entry > tp1 > tp2"}
    stop_frac = abs(entry-stop)/entry
    rr = abs(tp2-entry)/abs(entry-stop)
    if rr < 2.0: return {"ok": False, "paper_only": True, "symbol": symbol, "reason": f"盈亏比 {rr:.2f} < 1:2"}
    risk = equity * RISK_PER_TRADE
    # Size to the 4% loss budget including estimated round-trip taker fees and slippage.
    # Assumption: taker 0.05%/side + slippage 0.02%/side.
    estimated_round_trip_cost_frac = 2 * (0.0005 + 0.0002)
    risk_cost_frac = stop_frac + estimated_round_trip_cost_frac
    nominal = risk/risk_cost_frac if risk_cost_frac else 0.0
    ctval, lot, minsz = rules["ctVal"], rules["lotSz"], rules["minSz"]
    if rules["ctValCcy"] not in (rules.get("baseCcy"), symbol[:-4], "", "USDT"):
        return {"ok": False, "paper_only": True, "symbol": symbol, "reason": f"合约面值币种 {rules['ctValCcy']} 与基础币 {rules.get('baseCcy')} 不一致，拒绝错误估算"}
    contract_value_usdt = ctval * entry
    contracts = math.floor((nominal / contract_value_usdt) / lot + 1e-10) * lot if contract_value_usdt > 0 else 0
    if contracts < minsz:
        return {"ok": False, "paper_only": True, "symbol": symbol, "reason": f"按 4% 风险计算合约张数 {contracts:g} 低于 OKX 最小张数 {minsz:g}"}
    qty = contracts * ctval
    notional = qty * entry
    leverage_needed = notional / equity
    if leverage_needed > MAX_LEVERAGE:
        return {"ok": False, "paper_only": True, "symbol": symbol, "reason": f"所需杠杆 {leverage_needed:.2f}x 超过上限 {MAX_LEVERAGE}x"}
    tp1_contracts = math.floor((contracts/2)/lot)*lot
    if tp1_contracts < minsz:
        return {"ok": False, "paper_only": True, "symbol": symbol, "reason": "合约张数太少，无法按最小步长拆分 TP1 半仓"}
    return {"ok":True,"paper_only":True,"symbol":symbol,"side":side,"exchange_side":binance_side,
            "exchange":"OKX","instId":rules["instId"],"entry":entry,"stop":stop,"tp1":tp1,"tp2":tp2,
            "equity_usdt":equity,"ai_capital_usdt":_AI_CAPITAL_USDT,"capital_capped":bool(eq_req and eq_req>_AI_CAPITAL_USDT),
            "risk_usdt":round(risk,6),"risk_pct":RISK_PER_TRADE*100,
            "estimated_stop_loss_usdt":round(nominal*stop_frac,6),
            "estimated_round_trip_cost_usdt":round(nominal*estimated_round_trip_cost_frac,6),
            "portfolio_risk_cap_pct":MAX_PORTFOLIO_RISK*100,
            "stop_distance_pct":round(stop_frac*100,4),"reward_risk":round(rr,2),
            "nominal_usdt":round(nominal,4),"quantity":qty,"base_quantity":qty,"contracts":contracts,
            "contract_value":ctval,"contract_value_currency":rules["ctValCcy"],"lot_size":lot,"min_contracts":minsz,
            "notional_usdt":round(notional,4),"tp1_quantity":tp1_contracts*ctval,
            "tp2_quantity":round(qty-tp1_contracts*ctval,12),"leverage":max(1,math.ceil(leverage_needed)),"leverage_cap":MAX_LEVERAGE,
            "order_type":"PAPER_MARKET","stop_type":"PAPER_STOP","tp_type":"PAPER_TAKE_PROFIT"}


import base64
import threading as _threading
_LIVE_LOCK = _threading.Lock()
OKX_REST = "https://www.okx.com"


def _okx_call(method: str, path: str, params: Optional[dict] = None,
              body: Optional[dict] = None) -> dict[str, Any]:
    key, secret, passphrase = _okx_creds()
    req_path = path + ("?" + urllib.parse.urlencode(params) if params else "")
    body_s = json.dumps(body, separators=(",", ":")) if body else ""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + \
        f"{datetime.now(timezone.utc).microsecond // 1000:03d}Z"
    sign = base64.b64encode(hmac.new(secret.encode(), (ts + method + req_path + body_s).encode(),
                                     hashlib.sha256).digest()).decode()
    headers = {"OK-ACCESS-KEY": key, "OK-ACCESS-SIGN": sign, "OK-ACCESS-TIMESTAMP": ts,
               "OK-ACCESS-PASSPHRASE": passphrase, "Content-Type": "application/json"}
    if _env_bool("OKX_DEMO", False):
        headers["x-simulated-trading"] = "1"
    r = requests.request(method, OKX_REST + req_path, headers=headers,
                         data=body_s or None, timeout=15)
    try:
        return r.json()
    except ValueError:
        return {"code": f"http{r.status_code}", "msg": r.text[:200], "data": []}


def _okx_ok(resp: dict[str, Any]) -> bool:
    if resp.get("code") != "0":
        return False
    return all(str(d.get("sCode", "0")) == "0" for d in resp.get("data", []) if isinstance(d, dict))


def _okx_err(resp: dict[str, Any]) -> str:
    for d in resp.get("data", []) or []:
        if isinstance(d, dict) and str(d.get("sCode", "0")) != "0":
            return f"{d.get('sCode')}: {d.get('sMsg')}"
    return f"{resp.get('code')}: {resp.get('msg')}"


def _fmt_px(px: float, tick: float) -> str:
    tick = tick if tick > 0 else 1e-8
    dec = max(0, -int(math.floor(math.log10(tick) + 1e-9))) if tick < 1 else 0
    return f"{round(round(px / tick) * tick, dec):.{dec}f}"


def _fmt_sz(x: float, lot: float) -> str:
    dec = max(0, -int(math.floor(math.log10(lot) + 1e-9))) if lot < 1 else 0
    return f"{x:.{dec}f}"


def execute_live_order(preview: dict[str, Any], signal_id: str = "") -> dict[str, Any]:
    """在 OKX 真实下单：市价开仓 + 两张 OCO 保护单（TP1 半仓、TP2 余仓，止损各覆盖）。

    保护单挂失败时立刻市价平掉刚开的仓，绝不留裸仓。
    """
    def fail(reason: str, **extra: Any) -> dict[str, Any]:
        return {"executed": False, "sent_to_exchange": bool(extra.pop("sent", False)),
                "live_trading": True, "reason": reason, **extra}

    st = _live_trading_status()
    if not st["live_trading"]:
        return fail(st["reason"], live_trading=False) | {"live_trading": False}
    try:
        symbol, inst = preview["symbol"], preview["instId"]
        rules = market_router.instrument_size_rules(symbol)
        lot, minsz, tick, ctval = rules["lotSz"], rules["minSz"], rules["tickSz"], rules["ctVal"]
        # 1) 账户模式 + 持仓 + 可用余额
        cfg = _okx_call("GET", "/api/v5/account/config")
        if cfg.get("code") != "0" or not cfg.get("data"):
            return fail("读取 OKX 账户配置失败：" + _okx_err(cfg))
        ls_mode = cfg["data"][0].get("posMode") == "long_short_mode"
        pos = _okx_call("GET", "/api/v5/account/positions", {"instType": "SWAP"})
        if pos.get("code") != "0":
            return fail("读取 OKX 持仓失败，不开新单：" + _okx_err(pos))
        open_pos = [x.get("instId") for x in pos.get("data", []) if abs(float(x.get("pos") or 0)) > 0]
        if open_pos:
            return fail(f"OKX 账户已有持仓 {open_pos}，最多同时 1 仓，不开新单")
        bal = _okx_call("GET", "/api/v5/account/balance", {"ccy": "USDT"})
        try:
            det = bal["data"][0]["details"][0]
            avail = float(det.get("availEq") or det.get("availBal") or 0)
        except (KeyError, IndexError, TypeError, ValueError):
            return fail("读取 OKX USDT 可用余额失败：" + _okx_err(bal))
        # 2) 本金取 AI 额度与真实可用余额的较小值，必要时按小本金重算仓位
        eq = min(float(preview["equity_usdt"]), avail)
        if eq <= 0:
            return fail(f"OKX 可用 USDT 余额为 {avail:g}，不开单")
        if eq < float(preview["equity_usdt"]) * 0.999:
            pv = _build_order_preview({"symbol": symbol, "side": preview["side"], "entry": preview["entry"],
                                       "stop": preview["stop"], "tp1": preview["tp1"], "tp2": preview["tp2"],
                                       "equity_usdt": eq})
            if not pv.get("ok"):
                return fail("按真实可用余额重算后无法开仓：" + str(pv.get("reason")))
            preview = pv
        lever = int(preview["leverage"])
        contracts = float(preview["contracts"])
        margin_need = float(preview["notional_usdt"]) / lever
        if margin_need * 1.05 > avail:
            return fail(f"可用保证金 {avail:.4f} 不足（需约 {margin_need:.4f} USDT）")
        side = "buy" if preview["side"] == "LONG" else "sell"
        close_side = "sell" if side == "buy" else "buy"
        ps = ({"posSide": "long" if preview["side"] == "LONG" else "short"} if ls_mode else {})
        # 3) 杠杆 + 市价开仓
        lv = _okx_call("POST", "/api/v5/account/set-leverage",
                       body={"instId": inst, "lever": str(lever), "mgnMode": "isolated", **ps})
        if lv.get("code") != "0":
            return fail("设置杠杆失败，不开单：" + _okx_err(lv))
        cl = "n" + uuid.uuid4().hex[:30]
        od = _okx_call("POST", "/api/v5/trade/order", body={
            "instId": inst, "tdMode": "isolated", "side": side, "ordType": "market",
            "sz": _fmt_sz(contracts, lot), "clOrdId": cl, **ps})
        if not _okx_ok(od):
            return fail("开仓下单被 OKX 拒绝：" + _okx_err(od), sent=True)
        ord_id = od["data"][0].get("ordId")
        filled, avg_px, fee_paid = 0.0, float(preview["entry"]), 0.0
        for _ in range(6):
            q = _okx_call("GET", "/api/v5/trade/order", {"instId": inst, "ordId": ord_id})
            if q.get("code") == "0" and q.get("data"):
                filled = float(q["data"][0].get("accFillSz") or 0)
                avg_px = float(q["data"][0].get("avgPx") or avg_px)
                fee_paid = abs(float(q["data"][0].get("fee") or 0))
                if q["data"][0].get("state") in ("filled", "canceled"):
                    break
            time.sleep(0.5)
        if filled <= 0:
            _okx_call("POST", "/api/v5/trade/cancel-order", body={"instId": inst, "ordId": ord_id})
            return fail("市价单未成交，已撤单，无持仓", sent=True, ord_id=ord_id)
        # 4) 保护单：TP1 半仓 / TP2 余仓，止损覆盖两张
        tp1_c = math.floor((filled / 2) / lot + 1e-10) * lot
        pieces = ([(tp1_c, preview["tp1"]), (filled - tp1_c, preview["tp2"])]
                  if tp1_c >= minsz and filled - tp1_c >= minsz else [(filled, preview["tp2"])])
        algo_ids, errs = [], []
        for sz, tp in pieces:
            r = _okx_call("POST", "/api/v5/trade/order-algo", body={
                "instId": inst, "tdMode": "isolated", "side": close_side, "ordType": "oco",
                "sz": _fmt_sz(sz, lot), "reduceOnly": True,
                "tpTriggerPx": _fmt_px(float(tp), tick), "tpOrdPx": "-1", "tpTriggerPxType": "last",
                "slTriggerPx": _fmt_px(float(preview["stop"]), tick), "slOrdPx": "-1",
                "slTriggerPxType": "last", **ps})
            if _okx_ok(r):
                algo_ids.append(r["data"][0].get("algoId"))
            else:
                errs.append(_okx_err(r))
        if errs:
            cp = _okx_call("POST", "/api/v5/trade/close-position",
                           body={"instId": inst, "mgnMode": "isolated", "autoCxl": True, **ps})
            return fail("保护单挂单失败，已立即市价平仓：" + "; ".join(errs),
                        sent=True, emergency_closed=(cp.get("code") == "0"),
                        emergency_close_error=None if cp.get("code") == "0" else _okx_err(cp),
                        ord_id=ord_id)
        return {"executed": True, "sent_to_exchange": True, "live_trading": True,
                "exchange": "OKX", "instId": inst, "side": preview["side"], "ord_id": ord_id,
                "filled_contracts": filled, "avg_fill_price": avg_px, "entry_fee_usdt": fee_paid, "leverage": lever,
                "stop": preview["stop"], "tp1": preview["tp1"], "tp2": preview["tp2"],
                "algo_ids": algo_ids, "okx_demo": _env_bool("OKX_DEMO", False),
                "reason": "实盘已开仓并挂好止损/止盈"}
    except Exception as exc:
        return fail(f"实盘下单异常：{type(exc).__name__}: {exc}。请到 OKX 手动核对持仓和保护单。", sent=True)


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


def fetch_trend(symbols: Optional[list[str]] = None) -> dict[str, Any]:
    """仅使用 OKX USDT 永续行情；只读取已收盘 K 线。"""
    requested = [market_router.normalize_symbol(x) for x in (symbols or ["BTCUSDT","ETHUSDT","SOLUSDT","XRPUSDT","DOGEUSDT"])]
    if "BTCUSDT" not in requested: requested.append("BTCUSDT")
    out: dict[str, Any] = {"source":"OKX-only-futures-klines","ok":False,"btc_cooperates":None,"markets":{},"error":None,"endpoint_used":{}}
    global _LAST_TREND_CLOSES
    _LAST_TREND_CLOSES = globals().get("_LAST_TREND_CLOSES", {})
    try:
        for symbol in dict.fromkeys(requested):
            market={}
            for interval in ("1h","4h"):
                candles=market_router.routed_candles(symbol,interval,100)
                closes=[float(x["close"]) for x in candles]
                if len(closes)<21: raise RuntimeError(f"{symbol} {interval} K线不足21根")
                market[interval]=_trend_from_closes(closes)
                _LAST_TREND_CLOSES[symbol]={**_LAST_TREND_CLOSES.get(symbol,{}),interval:closes}
                out["endpoint_used"][f"{symbol}:{interval}"]=candles[-1].get("source")
            h1,h4=market["1h"],market["4h"]
            aligned=h1["up"] is not None and h4["up"] is not None and h1["up"]==h4["up"]
            item={"symbol":symbol,"h1":h1,"h4":h4,"trend_1h_up":h1["up"],"trend_4h_up":h4["up"],
                  "aligned":aligned,"direction":"LONG" if aligned and h1["up"] else "SHORT" if aligned and h1["up"] is False else None}
            out["markets"][symbol]=item
            alias=_TREND_KEY.get(symbol)
            if alias: out[alias]=item
        btc=out["markets"].get("BTCUSDT",{})
        if btc.get("h1",{}).get("up") is not None and btc.get("h4",{}).get("up") is not None:
            out["btc_cooperates"]=bool(btc["h1"]["last"]>btc["h1"]["prev20"] and btc["h4"]["last"]>=btc["h4"]["prev20"])
        out["ok"]=True
    except Exception as e: out["error"]=f"OKX futures K线获取失败：{e}"
    return out


# ---------------------------------------------------------------- 统一评分
def unify(trend: dict, tg: dict) -> dict[str, Any]:
    """把趋势与 TG 结果统一成一个格式，按共振打分排序。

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


# ---------------------------------------------------------------- 模拟手续费估算（不读取任何交易所账户）
def _fee_estimate_for_notional(symbol: str, notional_usdt: float) -> dict[str, Any]:
    """Paper-only fee estimate: assumed 0.05% taker per side; not an account quote."""
    taker_rate = 0.0005
    one_side = float(notional_usdt) * taker_rate
    return {
        "symbol": symbol, "notional_usdt": round(notional_usdt, 4),
        "assumed_order_type": "MARKET (estimated Taker)",
        "taker_rate": taker_rate, "taker_percent": 0.05,
        "open_fee_estimate_usdt": round(one_side, 6),
        "close_fee_estimate_usdt": round(one_side, 6),
        "round_trip_fee_estimate_usdt": round(one_side * 2, 6),
        "actual_account_rate": False, "fee_source": "paper estimate only",
        "excludes": ["funding", "slippage", "liquidation fees"],
    }


# ---------------------------------------------------------------- FastAPI
app = FastAPI(title="NEXUS QUANT", version="1.9.2")


# ---------------------------------------------------------------- v1.8.3 修复
# 1) 内置模拟仓引擎：服务自己每 N 秒跑一次 _paper_engine_cycle()，
#    不再依赖外部 Worker / PAPER_ENGINE_TOKEN。PAPER_ENGINE_AUTORUN=false 可关闭。
# 2) 恢复 GET /（看板）、/health、/settings（v1.8.2 误删，dashboard.html 仍在调用）。
import threading

_ENGINE_STATE: dict[str, Any] = {"running": False, "last_run": None, "last_ok": None,
                                 "last_error": None, "last_actions": []}


def _engine_loop() -> None:
    try:
        interval = max(20, int(os.environ.get("PAPER_ENGINE_INTERVAL", "60")))
    except ValueError:
        interval = 60
    _ENGINE_STATE["running"] = True
    while True:
        try:
            res = _paper_engine_cycle()
            _ENGINE_STATE.update(last_ok=bool(res.get("ok")), last_error=res.get("source_error"),
                                 last_actions=res.get("actions", []))
        except Exception as exc:  # 引擎出错不能把线程带死
            _ENGINE_STATE.update(last_ok=False, last_error=f"{type(exc).__name__}: {exc}")
        _ENGINE_STATE["last_run"] = _now_iso()
        time.sleep(interval)


@app.on_event("startup")
def _start_paper_engine() -> None:
    if _env_bool("PAPER_ENGINE_AUTORUN", True) and not _ENGINE_STATE["running"]:
        threading.Thread(target=_engine_loop, name="paper-engine", daemon=True).start()


def _db_persistent() -> bool:
    return not str(PAPER_DB_PATH).startswith("/tmp/")


@app.get("/", response_class=HTMLResponse)
def dashboard_page():
    f = Path(__file__).with_name("dashboard.html")
    if not f.exists():
        return HTMLResponse("dashboard.html 不存在", status_code=404)
    return HTMLResponse(f.read_text(encoding="utf-8"))


@app.head("/")
def head_root():
    """UptimeRobot 默认用 HEAD 检查，GET 路由本身不回 HEAD 会 405；显式回 200 空体。"""
    return Response(status_code=200)


@app.get("/health")
def health() -> dict[str, Any]:
    st = _live_trading_status()
    return {"ok": True, "version": "1.9.2", "mode": "paper",
            "live_trading": bool(st.get("live_trading", False)), "live": st,
            "paper_engine": dict(_ENGINE_STATE),
            "paper_db_persistent": _db_persistent(), "paper_db_path": PAPER_DB_PATH,
            "paper_backtest_approved": PAPER_BACKTEST_APPROVED,
            "paper_auto_open_enabled": PAPER_AUTO_OPEN_ENABLED,
            "checked_at": _now_iso()}


@app.head("/health")
def head_health():
    """同上，供监控 HEAD 检查 /health 用。"""
    return Response(status_code=200)


@app.get("/settings")
def get_settings() -> dict[str, Any]:
    return {"ai_capital_usdt": _AI_CAPITAL_USDT, "live_enabled": _LIVE_ENABLED,
            "capital_presets": [5, 10, 15, 20, 50, 100],
            "risk_budget_usdt": round(_AI_CAPITAL_USDT * RISK_PER_TRADE, 8)}


@app.post("/settings")
def set_settings(payload: dict = Body(...), x_admin_token: Optional[str] = Header(default=None)):
    global _AI_CAPITAL_USDT
    token = _admin_token()
    if not token:
        return JSONResponse(status_code=503, content={"ok": False, "reason": "NEXUS_ADMIN_TOKEN 未配置"})
    if not x_admin_token or not hmac.compare_digest(x_admin_token, token):
        return JSONResponse(status_code=401, content={"ok": False, "reason": "管理令牌不正确"})
    try:
        value = float(payload.get("ai_capital_usdt"))
    except (TypeError, ValueError):
        return JSONResponse(status_code=400, content={"ok": False, "reason": "额度必须是数字"})
    if not (0.01 <= value <= 100000):
        return JSONResponse(status_code=400, content={"ok": False, "reason": "额度范围 0.01 至 100000"})
    _AI_CAPITAL_USDT = value
    persisted = _save_settings()
    return {"ok": True, "persisted": persisted, "ai_capital_usdt": value}


@app.get("/market/universe")
def market_universe() -> dict[str, Any]:
    """动态返回 OKX 在线 USDT 线性 SWAP 合约；仅 OKX 行情。"""
    try:
        okx_items = market_router.get_okx_universe()
        symbols = sorted(okx_items)
        return {"ok": True, "exchange": "OKX", "market_type": "USDT linear perpetual SWAP",
                "count": len(symbols), "symbols": symbols, "fallback": None,
                "cached_seconds": 600, "mode": "OKX_ONLY"}
    except Exception as exc:
        return {"ok": False, "primary": "OKX", "count": 0, "symbols": [], "error": str(exc)}


@app.get("/strategy")
def strategy_status() -> dict[str, Any]:
    return {"style":"balanced","risk_per_trade_pct":RISK_PER_TRADE*100,
            "risk_budget_usdt":round(_AI_CAPITAL_USDT*RISK_PER_TRADE,6),
            "max_leverage":MAX_LEVERAGE,"max_open_positions":MAX_OPEN_POSITIONS,
            "portfolio_open_risk_cap_pct":MAX_PORTFOLIO_RISK*100,
            "portfolio_open_risk_cap_usdt":round(_AI_CAPITAL_USDT*MAX_PORTFOLIO_RISK,6),
            "min_reward_risk":2.0,"take_profit_plan":"TP1 at 1R closes 50%; TP2 at 2R closes remainder",
            "entry_filter":"1H and 4H trend aligned; BTC cooperation required for longs",
            "paper_backtest_approved":PAPER_BACKTEST_APPROVED,
            "paper_auto_open_enabled":PAPER_AUTO_OPEN_ENABLED,
            "live_trading_hard_locked":True}

@app.post("/backtest/run")
def run_paper_backtest(payload: dict = Body(...)) -> dict[str, Any]:
    """Fetch up to 300 closed OKX candles per timeframe and backtest one symbol."""
    try:
        symbol=market_router.normalize_symbol(payload.get("symbol") or "BTCUSDT")
        market_router.get_instrument(symbol)
        h1=market_router.get_candles(symbol,"1h",300)
        h4=market_router.get_candles(symbol,"4h",300)
        result=paper_backtest.run_backtest(symbol,h1,h4,
                    initial_equity=min(float(payload.get("initial_equity_usdt") or _AI_CAPITAL_USDT),_AI_CAPITAL_USDT))
        result["data_source"]="OKX"
        result["strategy"]={"style":"balanced","risk_per_trade_pct":4,
                            "max_leverage":20,"max_open_positions":5,
                            "portfolio_risk_cap_pct":12}
        result["activation_note"]="回测结果仅用于评估；需人工检查报告并设置 PAPER_BACKTEST_APPROVED=true 与 PAPER_AUTO_OPEN_ENABLED=true 才会自动模拟开仓。"
        return result
    except Exception as exc:
        return {"ok":False,"symbol":payload.get("symbol"),"reason":f"OKX 回测数据获取或计算失败：{type(exc).__name__}: {exc}"}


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
            "trend_okx_klines": trend.get("ok"),
        },
        "skipped": skipped,
        "errors": errors,
        "live_trading": live["live_trading"],
        "paper_only": live["paper_only"],
        "rules": {
            "risk_per_trade": "权益的 4%（止损触发预算）",
            "max_open_positions": MAX_OPEN_POSITIONS,
            "max_leverage": MAX_LEVERAGE,
            "portfolio_risk_cap": "权益的 12%",
            "style": "balanced",
            "trend": "OKX USDT 线性永续；1h/4h 同向，摆动止损，RR >= 1:2；做多要求 BTC 配合；单笔风险 4%，杠杆上限 20x，组合风险上限 12%",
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
        snap = _paper_snapshot()
        snap["db_persistent"] = _db_persistent()
        return snap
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
    symbol = market_router.normalize_symbol(payload.get("symbol"))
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
    t = (trend.get("markets") or {}).get(symbol) or trend.get(_TREND_KEY.get(symbol, "")) or {}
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
    fr = okx_fee_rates(symbol)
    taker = float(fr["taker"])
    fee_total = float(preview["notional_usdt"]) * taker * 2
    fee_estimate = {"symbol": symbol, "notional_usdt": preview["notional_usdt"],
                    "taker_rate": taker, "maker_rate": fr.get("maker"),
                    "actual_account_rate": fr["actual_account_rate"], "fee_source": fr["fee_source"],
                    "round_trip_fee_estimate_usdt": round(fee_total, 8),
                    "excludes": ["funding", "slippage", "liquidation fees"]}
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
    return {"dry_run": True, "executed": False, "sent_to_exchange": False,
            "live_trading": _live_trading_status()["live_trading"],
            "preview": preview if preview.get("ok") else None,
            "reason": preview.get("reason") if not preview.get("ok")
                      else "演练通过：只返回预览，未发给币安，未记仓",
            **({"ok": preview["ok"]} if not preview.get("ok") else {})}


@app.post("/trade/live")
def trade_live(payload: dict = Body(...),
               x_trade_confirmation_token: Optional[str] = Header(default=None)) -> dict[str, Any]:
    """手动实盘入口：需要 NEXUS_TRADE_CONFIRMATION_TOKEN 请求头，入参同 /trade/dry-run。
    自动入口是 /webhook/signal；两者共用同一套 OKX 下单与保护单逻辑。"""
    token = os.environ.get("NEXUS_TRADE_CONFIRMATION_TOKEN", "")
    if not token or not x_trade_confirmation_token or not hmac.compare_digest(x_trade_confirmation_token, token):
        return {"executed": False, "sent_to_exchange": False,
                "reason": "NEXUS_TRADE_CONFIRMATION_TOKEN 未配置或请求头不正确"}
    pv = _build_order_preview(payload or {})
    if not pv.get("ok"):
        return {"executed": False, "sent_to_exchange": False, "reason": pv.get("reason")}
    with _LIVE_LOCK:
        return execute_live_order(pv, str((payload or {}).get("id") or ""))


# ---------------------------------------------------------------- Webhook 端点（v1.5.0）
@app.post("/webhook/signal")
def webhook_signal(request: Request, payload: dict = Body(...)) -> dict[str, Any]:
    """本地 Trend Workbench 直推信号入口（v1.5.0，不经 Telegram 中转）。

    认证：请求头 X-Webhook-Secret 或 Authorization: Bearer <secret>，
    密钥是 Render 环境变量 SIGNAL_WEBHOOK_SECRET；未设则端点关闭（503），
    密钥不对则 401。密钥绝不进日志、绝不进返回值。
    入参：symbol（OKX 在线 USDT 线性 SWAP，例如 BTCUSDT 或 BTC-USDT-SWAP）、direction（long/short）、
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
    try:
        symbol = market_router.normalize_symbol(symbol)
        market_router.get_instrument(symbol)
    except Exception as exc:
        return JSONResponse(status_code=400, content={"accepted":False,"status_code":400,"reason":f"仅接受 OKX 在线 USDT 线性永续合约：{exc}"})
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
    trend = fetch_trend([symbol, "BTCUSDT"])
    check = _validate_webhook_signal({**payload, "symbol": symbol}, trend)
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
                "mode": "paper", "sent_to_exchange": False,
                "executed": bool(paper_result.get("opened")),
                "paper_trade_opened": bool(paper_result.get("opened")),
                "paper_result": paper_result,
                "reason": ("模拟仓已创建，未发送币安订单" if paper_result.get("opened")
                           else f"信号已接收但未开模拟仓：{paper_result.get('reason')}"),
                **record}
    # 实盘：信号过风控后自动下单（没信号不下；非 OKX 在线合约在前面已被拒绝）。
    with _LIVE_LOCK:
        live_result = execute_live_order(preview, signal_id)
    _paper_init()
    with _paper_connect() as conn:
        conn.execute("INSERT OR IGNORE INTO paper_signals VALUES(?,?,?,?,?,?,?)", (
            signal_id, symbol, record["direction"], json.dumps(record, ensure_ascii=False),
            "live_opened" if live_result.get("executed") else "live_failed",
            None if live_result.get("executed") else live_result.get("reason"), _now_iso()))
        _paper_event(conn, signal_id, "LIVE_OPENED" if live_result.get("executed") else "LIVE_FAILED",
                     json.loads(json.dumps(live_result, default=str)))
        conn.commit()
    _WEBHOOK_CANDIDATES.append({**record, "mode": "live", "executed": bool(live_result.get("executed")),
                                "paper_reason": live_result.get("reason")})
    del _WEBHOOK_CANDIDATES[:-20]
    return {"accepted": True, "duplicate": False, "status_code": 200, "mode": "live",
            "sent_to_exchange": bool(live_result.get("sent_to_exchange")),
            "executed": bool(live_result.get("executed")),
            "reason": live_result.get("reason"), "live_result": live_result, **record}


@app.post("/live/switch")
def live_switch(payload: dict = Body(...), x_admin_token: Optional[str] = Header(default=None)):
    """实盘开关入口：{"enabled": true/false}。需要管理令牌；开启还要求 OKX Key 已配置。"""
    global _LIVE_ENABLED
    token = _admin_token()
    if not token:
        return JSONResponse(status_code=503, content={"ok": False, "reason": "NEXUS_ADMIN_TOKEN 未配置"})
    if not x_admin_token or not hmac.compare_digest(x_admin_token, token):
        return JSONResponse(status_code=401, content={"ok": False, "reason": "管理令牌不正确"})
    enabled = (payload or {}).get("enabled")
    if not isinstance(enabled, bool):
        return JSONResponse(status_code=400, content={"ok": False, "reason": "enabled 必须是 true/false"})
    if enabled and not all(_okx_creds()):
        return JSONResponse(status_code=400, content={"ok": False,
                            "reason": "Render 里还没配齐 OKX_API_KEY / OKX_API_SECRET / OKX_API_PASSPHRASE"})
    _LIVE_ENABLED = enabled
    persisted = _save_settings()
    return {"ok": True, "persisted": persisted, "live_enabled": _LIVE_ENABLED,
            "status": _live_trading_status()}


# ---------------------------------------------------------------- OKX 手续费
_FEE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_FALLBACK_TAKER = 0.0005


def okx_fee_rates(symbol: str) -> dict[str, Any]:
    """OKX 账户真实费率（/api/v5/account/trade-fee，按 instFamily 取，缓存 10 分钟）。
    没配 Key 或查询失败时退回 0.05% 假设，并在 fee_source 里明说。"""
    sym = market_router.normalize_symbol(symbol)
    fam = sym[:-4] + "-USDT" if sym.endswith("USDT") else sym
    now = time.time()
    hit = _FEE_CACHE.get(fam)
    if hit and now - hit[0] < 600:
        return hit[1]
    fallback = {"taker": _FALLBACK_TAKER, "maker": _FALLBACK_TAKER * 0.4, "actual_account_rate": False,
                "fee_source": "假设值 0.05%（未取到 OKX 账户真实费率）"}
    if not all(_okx_creds()):
        return fallback
    try:
        r = _okx_call("GET", "/api/v5/account/trade-fee", {"instType": "SWAP", "instFamily": fam})
        d = r["data"][0]
        out = {"taker": abs(float(d["taker"])), "maker": abs(float(d["maker"])),
               "fee_level": d.get("level"), "actual_account_rate": True,
               "fee_source": "OKX 账户真实费率（trade-fee 接口）"}
        _FEE_CACHE[fam] = (now, out)
        return out
    except Exception:
        return fallback


@app.get("/fees")
def fees(symbol: str = "BTCUSDT") -> dict[str, Any]:
    try:
        return {"symbol": market_router.normalize_symbol(symbol), **okx_fee_rates(symbol)}
    except Exception as exc:
        return {"symbol": symbol, "error": str(exc)}
