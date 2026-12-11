"""NEXUS QUANT — OKX USDT 永续信号与交易服务（v2.0.0-p30，阶段 5/6：策略竞争、自动淘汰、晋级与实盘安全）

行情：仅使用 OKX 在线 USDT 线性永续合约，不调用 Binance 行情或下单接口。
默认：纸面模式；三档交易模式（纸面/模拟盘/实盘）由看板切换，实盘路径可用
但默认关闭，必须配置 OKX API 凭据并经管理面板人工切到实盘才下单。
风控：单笔风险预算 4%，杠杆上限 20x，同时最多 5 个持仓，同币种禁止重复开仓。
实盘执行：读取 OKX 账户余额与持仓，逐仓设置杠杆，市价开仓并立即挂 OCO 止损/止盈；
保护单创建失败时尝试紧急平仓。系统不提供提现功能。
免费 Render 无持久磁盘时，SQLite 放在 /tmp，重启后模拟账本可能丢失。
"""

import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import requests
import market_router
import signal_engine
import signal_scanner
import risk_engine
import backtest_v2
import review_engine
import strategies
import strategy_backtest
import strategy_lab
import funnel
import screener
from fastapi import Body, FastAPI, Header, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

VERSION = "2.0.0-p30"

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
# v2.0.0-p15：三档交易模式（paper/demo/live），是下单环境的唯一控制。
# paper=只记纸面账本不下 OKX 单；demo=下单走 OKX 模拟盘环境 + 模拟盘密钥；
# live=下单走真实 OKX + 实盘密钥。_LIVE_ENABLED 是模式的同步镜像
# （mode != "paper"），_live_trading_status() 仍读它当 requested。
TRADE_MODES = ("paper", "demo", "live")
_TRADE_MODE = "paper"
_TRADE_MODE_PREV = None
try:
    _saved_mode = json.loads(AI_SETTINGS_PATH.read_text(encoding="utf-8")).get("trade_mode")
    if isinstance(_saved_mode, str) and _saved_mode in TRADE_MODES:
        _TRADE_MODE = _saved_mode
    _saved_prev = json.loads(AI_SETTINGS_PATH.read_text(encoding="utf-8")).get("trade_mode_prev")
    if isinstance(_saved_prev, str) and _saved_prev in ("demo", "live"):
        _TRADE_MODE_PREV = _saved_prev
except (OSError, ValueError):
    pass
if _TRADE_MODE != "paper":
    _LIVE_ENABLED = True
# 阶段 6：一键停止新开仓。同时写设置文件和数据库（Render 免费实例的文件重启会丢，数据库是准的）
_ENTRIES_HALTED = False
try:
    _saved_halt = json.loads(AI_SETTINGS_PATH.read_text(encoding="utf-8")).get("entries_halted")
    if isinstance(_saved_halt, bool):
        _ENTRIES_HALTED = _saved_halt
except (OSError, ValueError):
    pass


def _save_settings() -> bool:
    try:
        AI_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        AI_SETTINGS_PATH.write_text(json.dumps({"ai_capital_usdt": _AI_CAPITAL_USDT,
                                                "live_enabled": _LIVE_ENABLED,
                                                "entries_halted": _ENTRIES_HALTED,
                                                "trade_mode": _TRADE_MODE,
                                                "trade_mode_prev": _TRADE_MODE_PREV}), encoding="utf-8")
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
# v2.0.0-p15：真正发单必须同时满足三条，缺一不可：
#   交易模式是 demo 或 live（默认 paper） AND DRY_RUN=false（默认 true）
#   AND 对应那套 OKX 密钥（demo 用 OKX_DEMO_API_*，live 用 OKX_API_*）已齐全。
# 模式由看板三档切换，持久化在设置文件和数据库；OKX_DEMO 环境变量只在
# 首次启动、没有任何模式记录时决定默认模式，之后改它不再切换环境。
# 只要有一条不满足，就只做模拟 / 演练，绝不调用 OKX 下单接口。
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
MAX_LEVERAGE = 20  # 用户确认的最高杠杆上限；实际杠杆按风险和保证金动态计算
RISK_PER_TRADE = 0.04  # 单笔风险预算 = 可用策略本金的 4%
MAX_OPEN_POSITIONS = 5  # 实盘的最大同时持仓数
MAX_PAPER_POSITIONS = 6  # v2.0.0-p13：模拟盘最多同时 6 个仓（p7 起曾不设上限，2026-12-09 用户改为 6 仓）
MARGIN_BUFFER = 1.05  # v2.0.0-p14：开仓保证金缓冲，与实盘 execute_live_order 同款 5%
# 本进程内实盘仓缓存；真正持仓以 OKX 账户为准，每次开仓前重新读取 OKX。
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

# v1.9.4: PostgreSQL (Supabase) is preferred when DATABASE_URL is configured.
# SQLite remains available for local development/tests and legacy deployments.
PAPER_DB_PATH = os.environ.get("PAPER_DB_PATH", "/tmp/paper-trading.sqlite3")
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
# v2.0.0-p13：模拟盘最多同时 6 个仓（实盘上限见 MAX_OPEN_POSITIONS=5）；上限只拦新开单，不平已有仓。
# 模拟账本的“读风险→开仓”和引擎周期互斥，防止并发信号一起突破组合限制
_PAPER_LOCK = threading.RLock()


class _PostgresCompat:
    """Small sqlite-like adapter for the paper ledger's limited SQL surface."""
    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql: str, params=()):
        from psycopg2.extras import RealDictCursor
        sql = sql.replace("?", "%s")
        sql = sql.replace("MAX(0,remaining_qty-%s)", "GREATEST(0,remaining_qty-%s)")
        ignored = sql.lstrip().upper().startswith("INSERT OR IGNORE INTO")
        if ignored:
            sql = sql.replace("INSERT OR IGNORE INTO", "INSERT INTO", 1) + " ON CONFLICT DO NOTHING"
        cur = self.raw.cursor(cursor_factory=RealDictCursor)
        cur.execute(sql, params)
        return cur

    def commit(self):
        self.raw.commit()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type:
            self.raw.rollback()
        else:
            self.raw.commit()
        self.raw.close()
        return False


def _paper_connect():
    if DATABASE_URL:
        try:
            import psycopg2
        except ImportError as exc:
            raise RuntimeError("已设置 DATABASE_URL，但缺少 psycopg2-binary 依赖") from exc
        raw = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=10)
        return _PostgresCompat(raw)
    path = Path(PAPER_DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=20000")
    return conn


def _paper_init() -> None:
    with _paper_connect() as conn:
        if DATABASE_URL:
            conn.execute("""CREATE TABLE IF NOT EXISTS paper_signals (
                signal_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, direction TEXT NOT NULL,
                payload_json TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
                created_at TEXT NOT NULL)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS paper_positions (
                id BIGSERIAL PRIMARY KEY, signal_id TEXT UNIQUE NOT NULL,
                symbol TEXT NOT NULL, side TEXT NOT NULL, entry DOUBLE PRECISION NOT NULL,
                stop DOUBLE PRECISION NOT NULL, tp1 DOUBLE PRECISION NOT NULL, tp2 DOUBLE PRECISION NOT NULL,
                quantity DOUBLE PRECISION NOT NULL, remaining_qty DOUBLE PRECISION NOT NULL,
                tp1_done INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL,
                realized_pnl DOUBLE PRECISION NOT NULL DEFAULT 0, fees_paid DOUBLE PRECISION NOT NULL DEFAULT 0,
                opened_at TEXT NOT NULL, closed_at TEXT, last_price DOUBLE PRECISION,
                preview_json TEXT NOT NULL)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS paper_events (
                id BIGSERIAL PRIMARY KEY, signal_id TEXT, event TEXT NOT NULL,
                detail_json TEXT NOT NULL, created_at TEXT NOT NULL)""")
            # v2.0.0-p11：实盘持仓账本（服务自己开过仓的才记，重启/重部署后靠它 + OKX 持仓找回在管仓）
            conn.execute("""CREATE TABLE IF NOT EXISTS live_positions (
                id BIGSERIAL PRIMARY KEY, signal_id TEXT UNIQUE NOT NULL,
                symbol TEXT NOT NULL, inst_id TEXT NOT NULL, side TEXT NOT NULL,
                entry DOUBLE PRECISION NOT NULL, stop DOUBLE PRECISION NOT NULL,
                tp1 DOUBLE PRECISION NOT NULL, tp2 DOUBLE PRECISION NOT NULL,
                quantity DOUBLE PRECISION NOT NULL, remaining_qty DOUBLE PRECISION NOT NULL,
                algo_ids TEXT NOT NULL, ladder_level DOUBLE PRECISION NOT NULL DEFAULT 0,
                best_price DOUBLE PRECISION, atr DOUBLE PRECISION, r_distance DOUBLE PRECISION,
                status TEXT NOT NULL, opened_at TEXT NOT NULL, closed_at TEXT,
                last_price DOUBLE PRECISION, meta_json TEXT NOT NULL DEFAULT '{}')""")
            conn.execute("""CREATE TABLE IF NOT EXISTS live_events (
                id BIGSERIAL PRIMARY KEY, signal_id TEXT, event TEXT NOT NULL,
                detail_json TEXT NOT NULL, created_at TEXT NOT NULL)""")
        else:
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
            # v2.0.0-p11：实盘持仓账本（同上，SQLite 版）
            conn.execute("""CREATE TABLE IF NOT EXISTS live_positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, signal_id TEXT UNIQUE NOT NULL,
                symbol TEXT NOT NULL, inst_id TEXT NOT NULL, side TEXT NOT NULL,
                entry REAL NOT NULL, stop REAL NOT NULL,
                tp1 REAL NOT NULL, tp2 REAL NOT NULL,
                quantity REAL NOT NULL, remaining_qty REAL NOT NULL,
                algo_ids TEXT NOT NULL, ladder_level REAL NOT NULL DEFAULT 0,
                best_price REAL, atr REAL, r_distance REAL,
                status TEXT NOT NULL, opened_at TEXT NOT NULL, closed_at TEXT,
                last_price REAL, meta_json TEXT NOT NULL DEFAULT '{}')""")
            conn.execute("""CREATE TABLE IF NOT EXISTS live_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, signal_id TEXT, event TEXT NOT NULL,
                detail_json TEXT NOT NULL, created_at TEXT NOT NULL)""")
        # 阶段 5：策略状态表（新表，不动旧表；SQLite / PostgreSQL 通用）。strategy='__halt__' 行存一键停止开仓标志
        conn.execute("""CREATE TABLE IF NOT EXISTS strategy_state (
            strategy TEXT PRIMARY KEY, status TEXT NOT NULL, reason TEXT,
            updated_at TEXT NOT NULL, approved_at TEXT, approved_note TEXT)""")
        conn.commit()


def _paper_event(conn: sqlite3.Connection, signal_id: str | None,
                 event: str, detail: dict[str, Any]) -> None:
    conn.execute("INSERT INTO paper_events(signal_id,event,detail_json,created_at) VALUES(?,?,?,?)",
                 (signal_id, event, json.dumps(detail, ensure_ascii=False), _now_iso()))


# ---------------------------------------------------------------- 实盘持仓账本（v2.0.0-p11）
# 实盘持仓只记在内存字典 _OPEN_LIVE_POSITIONS 里，重启/重部署就丢了，引擎
# 也不监控。本版起开仓成功后写 live_positions 表，监控靠它 + OKX 持仓找回
# 在管仓；STOP_MOVED 等实盘事件写 live_events 表，与模拟盘事件分开。
def _live_event(conn: sqlite3.Connection, signal_id: str | None,
                event: str, detail: dict[str, Any]) -> None:
    conn.execute("INSERT INTO live_events(signal_id,event,detail_json,created_at) VALUES(?,?,?,?)",
                 (signal_id, event, json.dumps(detail, ensure_ascii=False), _now_iso()))


def _live_record_open(conn: sqlite3.Connection, signal_id: str, symbol: str, inst_id: str,
                      side: str, entry: float, stop: float, tp1: float, tp2: float,
                      quantity: float, algo_ids: list[str], atr: Optional[float],
                      r_distance: float) -> None:
    """保护单全部挂好后记一条实盘仓记录。只在 execute_live_order 成功后调用；
    调用时外层已持有 _LIVE_LOCK，这里不再加锁。"""
    conn.execute("""INSERT OR IGNORE INTO live_positions(
        signal_id,symbol,inst_id,side,entry,stop,tp1,tp2,quantity,remaining_qty,
        algo_ids,ladder_level,best_price,atr,r_distance,status,opened_at,meta_json)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,'OPEN',?,'{}')""", (
        signal_id, symbol, inst_id, side, entry, stop, tp1, tp2, quantity, quantity,
        json.dumps(list(algo_ids), ensure_ascii=False), entry, atr, r_distance, _now_iso()))
    _OPEN_LIVE_POSITIONS[symbol] = {"instId": inst_id, "side": side, "entry": entry, "stop": stop}


def _live_ladder_on() -> bool:
    """LIVE_LADDER_ON 默认 1：0 关闭实盘阶梯（模拟盘阶梯用 LADDER_ON，不受影响）。"""
    return _env_bool("LIVE_LADDER_ON", True)


def _locked_margin(preview: Optional[dict[str, Any]], entry: Optional[float],
                    qty: Optional[float]) -> float:
    """v2.0.0-p14：逐仓保证金 = 名义 / 杠杆。preview 缺 notional/leverage
    时按 entry×qty / 20（老仓兼容，20 是实盘杠杆上限）。"""
    pv = preview or {}
    notional = _f(pv.get("notional_usdt"))
    if not notional or notional <= 0:
        notional = (entry or 0.0) * (qty or 0.0)
    lev = _f(pv.get("leverage")) or 20.0
    if not notional or notional <= 0 or not lev or lev <= 0:
        return 0.0
    return notional / lev


def _paper_used_margin(open_rows: Any) -> float:
    """未平模拟仓已锁保证金之和。开仓时记的 locked_margin_usdt 直接用；
    老仓没有这个键时按 entry×remaining/20 补（TP1 后剩余数量已变小）。"""
    total = 0.0
    for r in open_rows:
        try:
            pv = json.loads(r["preview_json"] or "{}")
        except (ValueError, TypeError):
            pv = {}
        locked = _f(pv.get("locked_margin_usdt"))
        if locked is None:
            locked = _locked_margin(pv, float(r["entry"]), float(r["remaining_qty"]))
        total += locked or 0.0
    return total


def _paper_margin_status(conn: Any) -> tuple[float, float, float]:
    """返回 (equity, used, free)：equity = 本金 + 已实现 + 未实现（与 /paper
    同款定义）；used = 未平仓已锁保证金之和；free = max(0, equity − used)。"""
    open_rows = conn.execute("SELECT * FROM paper_positions WHERE status='OPEN'").fetchall()
    all_rows = conn.execute("SELECT realized_pnl,fees_paid FROM paper_positions").fetchall()
    realized = sum(float(r["realized_pnl"]) - float(r["fees_paid"]) for r in all_rows)
    unrealized = 0.0
    for r in open_rows:
        mark = float(r["last_price"] or r["entry"])
        sign = 1.0 if r["side"] == "LONG" else -1.0
        unrealized += (mark - float(r["entry"])) * float(r["remaining_qty"]) * sign
    equity = _AI_CAPITAL_USDT + realized + unrealized
    used = _paper_used_margin(open_rows)
    return equity, used, max(0.0, equity - used)


def _paper_open_from_webhook(record: dict[str, Any], preview: dict[str, Any]) -> dict[str, Any]:
    """Persist a simulated position only; this function has no exchange calls."""
    _paper_init()
    with _paper_connect() as conn:
        if conn.execute("SELECT 1 FROM paper_signals WHERE signal_id=?", (record["signal_id"],)).fetchone():
            return {"opened": False, "reason": "signal_id 已存在，持久化去重"}
        existing = conn.execute("SELECT symbol FROM paper_positions WHERE status='OPEN'").fetchall()
        same = next((r["symbol"] for r in existing if r["symbol"] == record["symbol"]), None)
        # v2.0.0-p13：模拟盘最多同时 6 个仓（p7 起曾不设上限）；上限只拦新开单，
        # 已有仓不动。策略竞赛和 webhook 都走这个函数，所以一个口子就够了。
        # 实盘的 5 仓上限在 execute_live_order 里另行检查。
        if same:
            reason = "该币已有模拟仓：" + same
            conn.execute("INSERT INTO paper_signals VALUES(?,?,?,?,?,?,?)", (
                record["signal_id"], record["symbol"], record["direction"],
                json.dumps(record, ensure_ascii=False), "rejected", reason, _now_iso()))
            _paper_event(conn, record["signal_id"], "REJECTED", {"reason": reason, "open_symbols": [r["symbol"] for r in existing]})
            conn.commit()
            return {"opened": False, "reason": reason, "open_symbols": [r["symbol"] for r in existing]}
        if len(existing) >= MAX_PAPER_POSITIONS:
            reason = f"模拟仓已满（{len(existing)}/{MAX_PAPER_POSITIONS}），不开新单"
            conn.execute("INSERT INTO paper_signals VALUES(?,?,?,?,?,?,?)", (
                record["signal_id"], record["symbol"], record["direction"],
                json.dumps(record, ensure_ascii=False), "rejected", reason, _now_iso()))
            _paper_event(conn, record["signal_id"], "REJECTED", {"reason": reason, "open_symbols": [r["symbol"] for r in existing]})
            conn.commit()
            return {"opened": False, "reason": reason, "open_symbols": [r["symbol"] for r in existing]}
        # v2.0.0-p14：逐仓保证金门（与实盘同款 5% 缓冲）。目标杠杆定仓的
        # 预览保证金 ≈ 权益本身，权益恰好等于本金的平账上首单也可能被
        # 1.05 缓冲拦住——这是跟实盘一致的行为（实盘 avail 通常大于 AI
        # 额度所以能开；模拟盘权益高于本金、有浮盈时同样能开）。
        margin_need = _locked_margin(preview, _f(preview.get("entry")), _f(preview.get("quantity")))
        _eq, _used, free = _paper_margin_status(conn)
        if margin_need * MARGIN_BUFFER > free:
            reason = (f"保证金不足（可用 {free:.2f} U，需约 {margin_need * MARGIN_BUFFER:.2f} U，"
                      f"含 5% 缓冲）")
            conn.execute("INSERT INTO paper_signals VALUES(?,?,?,?,?,?,?)", (
                record["signal_id"], record["symbol"], record["direction"],
                json.dumps(record, ensure_ascii=False), "rejected", reason, _now_iso()))
            _paper_event(conn, record["signal_id"], "REJECTED", {"reason": reason, "open_symbols": [r["symbol"] for r in existing]})
            conn.commit()
            return {"opened": False, "reason": reason, "open_symbols": [r["symbol"] for r in existing]}
        conn.execute("INSERT INTO paper_signals VALUES(?,?,?,?,?,?,?)", (
            record["signal_id"], record["symbol"], record["direction"],
            json.dumps(record, ensure_ascii=False), "opened", None, _now_iso()))
        # v2.0.0-p9：新开仓把 1R（开仓止损距离）写进 preview；v1 路径的
        # preview 没有这个键时按 |entry - stop| 补（摆动止损距离即 1R）。
        if not _f(preview.get("r_distance")):
            preview = {**preview,
                       "r_distance": abs(float(preview["entry"]) - float(preview["stop"]))}
        # v2.0.0-p14：开仓时锁定的逐仓保证金，之后不变（平仓/TP1 不改它，
        # 可用保证金只按未平仓的 locked 之和算）。
        preview = {**preview, "locked_margin_usdt": round(margin_need, 8)}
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
        return {"opened": True, "position_id": conn.execute("SELECT currval(pg_get_serial_sequence('paper_positions','id')) AS id").fetchone()["id"] if DATABASE_URL else conn.execute("SELECT last_insert_rowid()").fetchone()[0],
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


def _wick_range(symbol: str, opened_at: str, preview_data: dict[str, Any]) -> tuple[Optional[float], Optional[float]]:
    """v2.0.0-p10：上次检查以来（或开仓以来）所有已收盘 1m K 线的最高/最低价，抓两次取价之间的影线。

    引擎每 60 秒才取一次最新价，影线打到止损或冲到 1R 又掉回来都看不到；而实盘的止损单在交易所里，
    影线一碰就成交。模拟盘不抓影线就比实盘乐观。已看过的 1m 起点记在 preview_json 的 wick_since。
    取不到数据就返回 (None, None)，引擎退回只看最新价（和 p9 一样）。"""
    try:
        since = preview_data.get("wick_since")
        if since is None:
            t0 = datetime.fromisoformat(opened_at).timestamp() * 1000
            since = (int(t0) // 60000 + 1) * 60000  # 开仓那一分钟不算（入场价之前的行情）
        rows = [b for b in market_router.cached_candles(symbol, "1m", 300, ttl=20) if b["time"] >= since]
        if not rows:
            return None, None
        preview_data["wick_since"] = rows[-1]["time"] + 60000
        return max(float(b["high"]) for b in rows), min(float(b["low"]) for b in rows)
    except Exception:
        return None, None


def _paper_engine_cycle() -> dict[str, Any]:
    """Simulated position manager. It never calls exchange order APIs."""
    with _PAPER_LOCK:
        return _paper_engine_cycle_locked()


def _paper_engine_cycle_locked() -> dict[str, Any]:
    _paper_init()
    prices = {}; actions=[]; trend_errors=[]
    with _paper_connect() as conn:
        rows=conn.execute("SELECT * FROM paper_positions WHERE status='OPEN'").fetchall()
        tickers = {}
        if rows:
            try:
                # 阶段 2：用最新成交价（原来用上一根 1h 收盘价，止损最多晚一小时）
                tickers = market_router.get_tickers(force=True)
            except Exception as exc:
                trend_errors.append(f"tickers: {exc}")
        for pos in rows:
            price = _f((tickers.get(pos["symbol"]) or {}).get("last"))
            if not price or not math.isfinite(price) or price<=0:
                actions.append({"signal_id":pos["signal_id"],"action":"skipped_no_price"}); continue
            prices[pos["symbol"]]=price
            side=pos["side"]
            try:
                preview_data=json.loads(pos["preview_json"] or "{}")
            except (ValueError, TypeError):
                preview_data={}
            # v2.0.0-p10：抓两次取价之间的 1m 影线（WICK_CHECK=false 关闭，退回只看最新价）
            wick_hi = wick_lo = None
            if _env_bool("WICK_CHECK", True):
                wick_hi, wick_lo = _wick_range(pos["symbol"], pos["opened_at"], preview_data)
            hi = max(price, wick_hi) if wick_hi is not None else price
            lo = min(price, wick_lo) if wick_lo is not None else price
            # 阶段 4：记录持仓期间见过的最高/最低价，复盘算最大浮盈/浮亏（p10 起含 1m 影线）
            preview_data["seen_high"]=max(_f(preview_data.get("seen_high"), float(pos["entry"])), hi)
            preview_data["seen_low"]=min(_f(preview_data.get("seen_low"), float(pos["entry"])), lo)
            # v2.0.0-p9：1R = 开仓止损距离。已存的直接用；缺失时按
            # atr_stop_mult × atr > |entry - 当前止损| 的顺序补（老仓
            # 止损从没动过，当前止损就是原始止损），补进 preview 后
            # 止损再动也不影响 R。
            entry=float(pos["entry"])
            r=_f(preview_data.get("r_distance"))
            if not r or r<=0:
                atr0=_f(preview_data.get("atr"))
                if atr0 and atr0>0:
                    r=atr0*risk_engine.config()["atr_stop_mult"]
                else:
                    r=abs(entry-float(pos["stop"]))
                if r and r>0:
                    preview_data["r_distance"]=r
            conn.execute("UPDATE paper_positions SET preview_json=? WHERE id=?",
                         (json.dumps(preview_data, ensure_ascii=False), pos["id"]))
            stop=float(pos["stop"]); tp1_done=bool(pos["tp1_done"])
            # 同一段时间里影线既碰到止损又碰到止盈，顺序未知：保守按止损优先（与回测一致）
            stop_hit = (price <= stop or lo <= stop) if side=="LONG" else (price >= stop or hi >= stop)
            tp1_hit = hi >= pos["tp1"] if side=="LONG" else lo <= pos["tp1"]
            tp2_hit = hi >= pos["tp2"] if side=="LONG" else lo <= pos["tp2"]
            if stop_hit:
                # 价格已越过止损时按实际看到的更差价格成交，不假设能成交在止损价
                fill = min(stop, price) if side=="LONG" else max(stop, price)
                # 止损被阶梯/跟踪抬过（ladder_level）的出场是保护性出场，不再记成“止损亏损”
                name = "TRAILING_STOP" if (tp1_done and preview_data.get("risk_model")=="v2") or preview_data.get("ladder_level") else "STOP_LOSS"
                _paper_close_piece(conn,pos,float(pos["remaining_qty"]),fill,name)
                conn.execute("UPDATE paper_positions SET status='CLOSED',closed_at=? WHERE id=?",(_now_iso(),pos["id"]))
                actions.append({"signal_id":pos["signal_id"],"action":name,"exit":fill})
                continue
            # v2.0.0-p14：逐仓强平（最新价或 1m 影线碰到强平价）。止损比强平价
            # 近时止损先触发（上面已处理）；止损比强平价远、或影线越过强平时，
            # 这里按强平价强制平掉，退出价取强平价，事件记 LIQUIDATED。
            # TP1 后剩余数量变小，已锁保证金按剩余/开仓数量等比折算，强平价
            # 与开仓时一致（与 OKX 部分平仓释放等比保证金的行为一致）。
            locked = _f(preview_data.get("locked_margin_usdt"))
            if locked is None:
                locked = _locked_margin(preview_data, entry, float(pos["remaining_qty"]))
            qty0 = _f(pos["quantity"]) or float(pos["remaining_qty"])
            eff_margin = locked * (float(pos["remaining_qty"]) / qty0) if qty0 and qty0 > 0 else locked
            liq = risk_engine.liquidation_price(side, entry, float(pos["remaining_qty"]), eff_margin)
            liq_hit = liq is not None and ((lo <= liq) if side == "LONG" else (hi >= liq))
            if liq_hit:
                _paper_close_piece(conn, pos, float(pos["remaining_qty"]), liq, "LIQUIDATED")
                conn.execute("UPDATE paper_positions SET status='CLOSED',closed_at=? WHERE id=?", (_now_iso(), pos["id"]))
                actions.append({"signal_id": pos["signal_id"], "action": "LIQUIDATED", "exit": liq})
                continue
            if tp1_hit and not tp1_done:
                tp1_base_qty=_f(preview_data.get("tp1_quantity")) or float(pos["quantity"])/2.0
                qty=min(float(pos["remaining_qty"]),tp1_base_qty)
                _paper_close_piece(conn,pos,qty,float(pos["tp1"]),"TP1_HALF_CLOSE")
                conn.execute("UPDATE paper_positions SET tp1_done=1 WHERE id=?",(pos["id"],))
                tp1_done=True
                actions.append({"signal_id":pos["signal_id"],"action":"TP1_HALF_CLOSE","exit":pos["tp1"]})
            # Re-read after TP1 to obtain remaining quantity.
            current=conn.execute("SELECT * FROM paper_positions WHERE id=?",(pos["id"],)).fetchone()
            if tp2_hit and current and current["status"]=="OPEN" and current["remaining_qty"]>0:
                qty=float(current["remaining_qty"])
                _paper_close_piece(conn,current,qty,float(pos["tp2"]),"TP2_FINAL_CLOSE")
                conn.execute("UPDATE paper_positions SET status='CLOSED',closed_at=? WHERE id=?",(_now_iso(),pos["id"]))
                actions.append({"signal_id":pos["signal_id"],"action":"TP2_FINAL_CLOSE","exit":pos["tp2"]})
                continue
            conn.execute("UPDATE paper_positions SET last_price=? WHERE id=?",(price,pos["id"]))
            # v2.0.0-p9：浮盈保护阶梯，对所有未平模拟仓都跑，不论
            # tp1_done、不论有没有 risk_model（p7 的缺陷：TP1 之前止
            # 损完全不动，浮盈没到 TP1 就全吐回去；老仓连 TP1 后的跟
            # 踪都没有）。TP1 之后已有的 2×ATR 跟踪继续跑，止损取阶
            # 梯价和跟踪价里更有利的那个；TP1/TP2 价格与触发逻辑不动。
            new_stop=stop; ladder_r=None
            if r and r>0:
                new_stop, ladder_r = risk_engine.ladder_stop(side, entry, stop, price, r, best=(hi if side=="LONG" else lo))
                if ladder_r is not None:
                    preview_data["ladder_level"]=max(_f(preview_data.get("ladder_level"), 0.0), ladder_r)
            atr=_f(preview_data.get("atr"))
            trail_ran=False
            if tp1_done and preview_data.get("risk_model")=="v2" and atr:
                trail_stop, best = risk_engine.trail_stop(side, entry, stop,
                    _f(preview_data.get("best_price"), entry), (hi if side=="LONG" else lo), atr)
                preview_data["best_price"]=best
                trail_ran=True
                new_stop = max(new_stop, trail_stop) if side=="LONG" else min(new_stop, trail_stop)
            if new_stop != stop:
                conn.execute("UPDATE paper_positions SET stop=?,preview_json=? WHERE id=?",
                             (new_stop, json.dumps(preview_data, ensure_ascii=False), pos["id"]))
                detail={"from":stop,"to":new_stop,"price":price}
                if ladder_r is not None:
                    detail["ladder_r"]=ladder_r
                _paper_event(conn,pos["signal_id"],"STOP_MOVED",detail)
                actions.append({"signal_id":pos["signal_id"],"action":"STOP_MOVED","stop":new_stop})
            elif trail_ran or ladder_r is not None:
                # 跟踪跑了但止损没动：best_price 仍要落库
                conn.execute("UPDATE paper_positions SET preview_json=? WHERE id=?",
                             (json.dumps(preview_data, ensure_ascii=False), pos["id"]))
        conn.commit()
    return {"ok":True,"mode":"paper","prices":prices,"actions":actions,"source_ok":not trend_errors,"source_error":"; ".join(trend_errors) or None,"checked_at":_now_iso()}


_LIVE_LADDER_STATE: dict[str, Any] = {"running": False, "last_run": None,
                                       "last_ok": None, "last_error": None, "last_actions": []}


def _live_ladder_cycle() -> dict[str, Any]:
    """实盘阶梯保护监控（v2.0.0-p15）：每 60 秒随模拟盘引擎一起跑。

    只动真格的条件：交易模式是 demo 或 live 且 DRY_RUN=false（门禁走
    _live_trading_status()，它按模式 + 开关镜像 + DRY_RUN + 密钥算；
    paper 模式下 live_trading 为 False，直接返回）。开关关着或 DRY_RUN=true
    时绝不碰 OKX（连 amend 也不调），直接返回。监控里任何异常都只记错误
    返回，不把引擎线程带死。halt（停止新开仓）只拦开新单，不拦保护性移止损。
    """
    _paper_init()
    if not _live_ladder_on():
        return {"ok": True, "live_ladder_on": False, "actions": []}
    st = _live_trading_status()
    if not st.get("live_trading"):
        return {"ok": True, "live_ladder_on": True, "live": False,
                "reason": st.get("reason"), "actions": []}
    try:
        with _LIVE_LOCK:
            return _live_ladder_cycle_locked()
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "actions": []}


def _live_ladder_cycle_locked() -> dict[str, Any]:
    """监控本体：调用时外层已持有 _LIVE_LOCK（与开仓、紧急平仓共用一把锁）。"""
    actions: list[dict[str, Any]] = []
    with _paper_connect() as conn:
        rows = conn.execute("SELECT * FROM live_positions WHERE status='OPEN'").fetchall()
        records = {r["symbol"]: dict(r) for r in rows[:5]}  # 实盘最多 5 个仓
    pos = _okx_call("GET", "/api/v5/account/positions", {"instType": "SWAP"})
    if pos.get("code") != "0":
        return {"ok": False, "error": "读取 OKX 持仓失败：" + _okx_err(pos), "actions": actions}
    okx_pos: dict[str, dict[str, Any]] = {}
    for x in pos.get("data", []) or []:
        try:
            if abs(float(x.get("pos") or 0)) > 0:
                okx_pos[x.get("instId")] = x
        except (TypeError, ValueError):
            continue
    al = _okx_call("GET", "/api/v5/trade/orders-algo-pending", {"ordType": "oco", "instType": "SWAP"})
    if al.get("code") != "0":
        return {"ok": False, "error": "读取未结 OCO 失败：" + _okx_err(al), "actions": actions}
    okx_algos: dict[str, list[dict[str, Any]]] = {}
    for a in al.get("data", []) or []:
        if a.get("algoId"):
            okx_algos.setdefault(a.get("instId"), []).append(a)
    # OKX 上有但表里没有的仓：不是服务开的，一律跳过并记日志，绝不动。
    for inst in okx_pos:
        if inst not in {r["inst_id"] for r in records.values()}:
            actions.append({"action": "skipped_unknown_live_position", "instId": inst})
    tickers: dict[str, Any] = {}
    try:
        tickers = market_router.get_tickers(force=True)
    except Exception:
        tickers = {}  # 没价就只做对账，不跑阶梯
    with _paper_connect() as conn:
        for symbol, rec in records.items():
            inst = rec["inst_id"]
            side = rec["side"]
            xp = okx_pos.get(inst)
            algos = okx_algos.get(inst, [])
            # 仓已平：持仓没了或 OCO 全没了 → 标 CLOSED。OCO 没了但持仓还在
            # 是裸仓，只记警告（没有 OCO 可改，也没法再保护），请人工核对。
            if xp is None or not algos:
                if xp is not None:
                    actions.append({"action": "closed_no_protection_left", "symbol": symbol,
                                    "warning": "OCO 保护单全没了但持仓还在（裸仓），请立刻到 OKX 手动核对"})
                conn.execute("UPDATE live_positions SET status='CLOSED',closed_at=? WHERE id=?",
                             (_now_iso(), rec["id"]))
                _OPEN_LIVE_POSITIONS.pop(symbol, None)
                actions.append({"action": "marked_closed", "symbol": symbol})
                continue
            # 重启后找回在管仓：内存字典丢了就按表记录补回来
            if symbol not in _OPEN_LIVE_POSITIONS:
                _OPEN_LIVE_POSITIONS[symbol] = {"instId": inst, "side": side,
                                                "entry": float(rec["entry"]), "stop": float(rec["stop"])}
            try:
                meta = json.loads(rec.get("meta_json") or "{}")
            except (ValueError, TypeError):
                meta = {}
            remaining = abs(float(xp.get("pos") or 0))
            try:
                opened_algos = json.loads(rec.get("algo_ids") or "[]")
            except (ValueError, TypeError):
                opened_algos = []
            # TP1 触发判断：剩余张数减少，或 OCO 张数比开仓时少了（TP1 那张已成交消失）
            tp1_done = bool(meta.get("tp1_done"))
            if remaining < float(rec["remaining_qty"]) - 1e-9 or len(algos) < len(opened_algos):
                tp1_done = True
            meta["tp1_done"] = tp1_done
            price = _f((tickers.get(symbol) or {}).get("last"))
            entry, stop = float(rec["entry"]), float(rec["stop"])
            if not price or not math.isfinite(price) or price <= 0:
                # 没价：只更新剩余张数/TP1 标记，不跑阶梯
                conn.execute("UPDATE live_positions SET remaining_qty=?, meta_json=? WHERE id=?",
                             (remaining, json.dumps(meta, ensure_ascii=False), rec["id"]))
                actions.append({"signal_id": rec["signal_id"], "action": "skipped_no_price"})
                continue
            # best 价用最新价和 1m 影线高低里更有利的那个（与模拟盘 p10 一致）
            wick_hi = wick_lo = None
            if _env_bool("WICK_CHECK", True):
                wick_state = {"wick_since": meta.get("wick_since")}
                wick_hi, wick_lo = _wick_range(symbol, rec["opened_at"], wick_state)
                if wick_state.get("wick_since") is not None:
                    meta["wick_since"] = wick_state["wick_since"]
            hi = max(price, wick_hi) if wick_hi is not None else price
            lo = min(price, wick_lo) if wick_lo is not None else price
            best = hi if side == "LONG" else lo
            r = _f(rec.get("r_distance")) or abs(entry - stop)
            new_stop, ladder_r = risk_engine.ladder_stop(side, entry, stop, price, r, best=best)
            best_price = _f(rec.get("best_price"), entry)
            if tp1_done:
                atr = _f(rec.get("atr"))
                if atr:
                    trail_stop, best_price = risk_engine.trail_stop(side, entry, stop, best_price, best, atr)
                    new_stop = max(new_stop, trail_stop) if side == "LONG" else min(new_stop, trail_stop)
            else:
                best_price = max(best_price, best) if side == "LONG" else min(best_price, best)
            ladder_level = _f(rec.get("ladder_level"), 0.0)
            if ladder_r is not None:
                ladder_level = max(ladder_level, ladder_r)
            base_update = (remaining, best_price, ladder_level, json.dumps(meta, ensure_ascii=False), price)
            if new_stop == stop:
                conn.execute("UPDATE live_positions SET remaining_qty=?, best_price=?, ladder_level=?, meta_json=?, last_price=? WHERE id=?",
                             (*base_update, rec["id"]))
                continue
            # 改止损只用原地修改，不撤单重挂。全部 OCO 都改；一张失败就全当失败，
            # 保留旧止损下轮重试（已改的那张下轮会再改到同一价，幂等）。
            tick = market_router.instrument_size_rules(symbol)["tickSz"]
            amended, errs = [], []
            for a in algos:
                rr = _okx_call("POST", "/api/v5/trade/amend-algos", body={
                    "instId": inst, "algoId": a["algoId"],
                    "newSlTriggerPx": _fmt_px(new_stop, tick)})
                if _okx_ok(rr):
                    amended.append(a["algoId"])
                else:
                    errs.append(_okx_err(rr))
            if errs:
                conn.execute("UPDATE live_positions SET remaining_qty=?, best_price=?, ladder_level=?, meta_json=?, last_price=? WHERE id=?",
                             (*base_update, rec["id"]))
                actions.append({"signal_id": rec["signal_id"], "action": "amend_failed",
                                "error": "; ".join(errs), "amended": amended})
                continue
            conn.execute("UPDATE live_positions SET stop=?, remaining_qty=?, best_price=?, ladder_level=?, meta_json=?, last_price=? WHERE id=?",
                         (new_stop, *base_update, rec["id"]))
            _live_event(conn, rec["signal_id"], "STOP_MOVED",
                        {"symbol": symbol, "side": side, "from": stop, "to": new_stop, "price": price,
                         "ladder_r": ladder_r, "algoIds": amended, "tp1_done": tp1_done})
            _OPEN_LIVE_POSITIONS[symbol]["stop"] = new_stop
            actions.append({"signal_id": rec["signal_id"], "action": "STOP_MOVED", "stop": new_stop})
        conn.commit()
    return {"ok": True, "actions": actions}


def _tunable_params() -> dict[str, float]:
    c = risk_engine.config()
    return {"SIGNAL_MIN_SCORE": signal_engine.min_score(), "ATR_STOP_MULT": c["atr_stop_mult"],
            "TRAIL_ATR_MULT": c["trail_atr_mult"]}


def _review_report() -> dict[str, Any]:
    _paper_init()
    with _paper_connect() as conn:
        rows = conn.execute("""SELECT p.*, s.payload_json FROM paper_positions p
            LEFT JOIN paper_signals s ON s.signal_id=p.signal_id
            WHERE p.status='CLOSED' ORDER BY p.id DESC LIMIT 500""").fetchall()
        rejected = conn.execute("""SELECT event,detail_json FROM paper_events
            WHERE event IN ('SIGNAL_GATE_REJECTED','RISK_REJECTED') ORDER BY id DESC LIMIT 500""").fetchall()
    trades, skipped = [], 0
    for r in rows:
        try:
            rec = review_engine.trade_record(dict(r), json.loads(r["preview_json"] or "{}"),
                                             json.loads(r["payload_json"] or "{}"))
        except (ValueError, TypeError, KeyError):
            rec = None
        if rec:
            trades.append(rec)
        else:
            skipped += 1
    counts: dict[str, int] = {}
    for r in rejected:
        reason = str(json.loads(r["detail_json"]).get("reason") or "未知")
        key = re.sub(r"[-+]?\d+(\.\d+)?%?", "N", reason)[:60]  # 去掉具体数字便于归类
        counts[key] = counts.get(key, 0) + 1
    top = dict(sorted(counts.items(), key=lambda x: -x[1])[:8])
    return {**review_engine.review(trades, _tunable_params(), top), "skipped_records": skipped}


def _risk_state() -> dict[str, Any]:
    _paper_init()
    with _paper_connect() as conn:
        positions=[dict(r) for r in conn.execute("SELECT * FROM paper_positions").fetchall()]
        day=_now_iso()[:10]
        events=[{"event":r["event"],"created_at":r["created_at"],"detail":json.loads(r["detail_json"])}
                for r in conn.execute("SELECT event,detail_json,created_at FROM paper_events WHERE created_at>=?",(day,)).fetchall()]
    state = risk_engine.account_state(_AI_CAPITAL_USDT, positions, events)
    # v2.0.0-p14：逐仓保证金占用。equity 用 /paper 同款定义（本金 + 已实现 +
    # 未实现），与 state["equity"]（风控口径，盈利不计入）不同，见 README。
    opened=[p for p in positions if p["status"]=="OPEN"]
    realized=sum(float(p.get("realized_pnl") or 0)-float(p.get("fees_paid") or 0) for p in positions)
    unrealized=sum((float(p.get("last_price") or p["entry"])-float(p["entry"]))
                   * float(p["remaining_qty"]) * (1 if p["side"]=="LONG" else -1) for p in opened)
    equity_paper=_AI_CAPITAL_USDT+realized+unrealized
    used=_paper_used_margin(opened)
    state["used_margin_usdt"]=round(used,8)
    state["equity_paper_usdt"]=round(equity_paper,8)
    state["free_margin_usdt"]=round(max(0.0, equity_paper-used),8)
    state["margin_used_pct"]=round(used/equity_paper,6) if equity_paper>0 else 0.0
    return state


def _risk_v2_preview(symbol: str, direction: str, entry: float, requested_equity: Optional[float],
                     score_result: Optional[dict[str, Any]]) -> dict[str, Any]:
    """阶段 2 模拟仓方案：ATR 价位 + 动态仓位 + 组合限制。调用方须持有 _PAPER_LOCK。
    仅模拟盘调用（实盘走 _validate_webhook_signal 的原逻辑）。v2.0.0-p22 起纸面
    新单按评分分档杠杆定名义价值（≥85→50x、75~85→30x、65~75→20x、<65→10x），
    名义另受可用保证金上限约束：杠杆 × 可用保证金 / 1.05，保证金门保留且必然
    能过；开一单锁掉大部分可用保证金，后续单按剩余可用缩小，自然开得少。
    v2.0.0-p23 起再加单笔止损金额上限：打到止损的亏损（含成本估计）
    不超过当前纸面权益的 30%，超过自动缩仓（risk_engine.stop_risk_cap_notional）。
    只影响纸面新单；现有持仓、模拟盘、实盘不动。"""
    score_result = score_result or {}
    score = score_result.get("score")
    atr = (score_result.get("indicators") or {}).get("atr")
    if not atr:  # SIGNAL_V2_GATE 关闭时自己算
        try:
            atr = signal_engine.atr(market_router.cached_candles(symbol, "1h", 100), 14)
        except Exception as exc:
            return {"ok": False, "reason": f"ATR 行情不可用，保守不开单：{exc}"}
    levels = risk_engine.atr_levels(direction, entry, atr, score)
    if not levels["ok"]:
        return levels
    state = _risk_state()
    if requested_equity and requested_equity > 0:
        state["equity"] = min(state["equity"], requested_equity)
    budget = risk_engine.risk_budget(state, direction, score, atr / entry * 100,
                                     RISK_PER_TRADE, MAX_LEVERAGE, unlimited=True)
    if not budget["ok"]:
        return budget
    tl = risk_engine.target_leverage(score)
    max_notional = budget["max_notional"]
    free_margin = state.get("free_margin_usdt")
    if tl and free_margin is not None:
        # v2.0.0-p20/p22：名义上限 = 目标杠杆 × 可用保证金 / 1.05。保证金
        # （名义/杠杆）× 1.05 缓冲恰好 ≤ 可用，保证金门必然能过；权益
        # 低于本金时也不会像 p7 定仓那样被缓冲永久拦住。
        max_notional = min(max_notional, tl * max(free_margin, 0.0) / MARGIN_BUFFER)
    # v2.0.0-p23：单笔止损金额上限。权益口径用纸面权益（本金+已实现+
    # 未实现，与 /paper 一致）；调用方给了更小的 requested_equity 时按小的算。
    equity_for_cap = state.get("equity_paper_usdt")
    if requested_equity and requested_equity > 0 and equity_for_cap:
        equity_for_cap = min(equity_for_cap, requested_equity)
    stop_cap_notional = risk_engine.stop_risk_cap_notional(
        equity_for_cap or 0.0, entry, levels["stop_distance"])
    capped_by_stop_risk = bool(stop_cap_notional is not None
                               and stop_cap_notional < max_notional)
    if capped_by_stop_risk:
        max_notional = stop_cap_notional
    preview = _build_order_preview(
        {"symbol": symbol, "side": direction, "entry": entry, "stop": levels["stop"],
         "tp1": levels["tp1"], "tp2": levels["tp2"], "equity_usdt": budget["equity"]},
        risk_usdt=budget["risk_usdt"], cost_rate=risk_engine.cost_rate(),
        max_notional=max_notional,
        target_leverage=tl, enforce_leverage_cap=False)
    if preview.get("ok"):
        preview.update(risk_model="v2", atr=atr, initial_stop=levels["stop"], best_price=entry,
                       r_distance=levels["stop_distance"],
                       risk_factors=budget["factors"], capped_by_portfolio=budget["capped_by_portfolio"],
                       capped_by_stop_risk=capped_by_stop_risk,
                       stop_risk_cap_usdt=(round(risk_engine.STOP_RISK_CAP_PCT_OF_EQUITY
                                                 * equity_for_cap, 8)
                                           if equity_for_cap else None),
                       params=_tunable_params())
    return preview


# v2.0.0-p8：/paper 瘦身。看板只用每仓 preview 里的 4 个字段
# （notional_usdt / leverage / tp1_quantity / tp2_quantity），其余 35 个
# 字段从不显示；signals 的完整 payload、events 里几 KB 的回测报告明细
# 也没有任何界面在用（grep 确认：全仓库只有 dashboard.html 读 /paper，
# 且只用上列字段 + 每仓行字段 + 前 3 条平仓的 symbol/side/realized/fees）。
# 顶层字段不变；preview 只留 4 个键，signals 去掉 payload，
# 超过 1KB 的 event 明细只留摘要（keys + 体积），其余小明细原样保留。
_PAPER_PREVIEW_KEEP = ("notional_usdt", "leverage", "tp1_quantity", "tp2_quantity")
_PAPER_EVENT_DETAIL_MAX_BYTES = 1024


def _paper_snapshot() -> dict[str, Any]:
    _paper_init()
    with _paper_connect() as conn:
        open_rows=conn.execute("SELECT * FROM paper_positions WHERE status='OPEN' ORDER BY id DESC").fetchall()
        closed=conn.execute("SELECT * FROM paper_positions WHERE status='CLOSED' ORDER BY id DESC LIMIT 50").fetchall()
        all_positions=conn.execute("SELECT realized_pnl,fees_paid FROM paper_positions").fetchall()
        signal_rows=conn.execute("SELECT * FROM paper_signals ORDER BY created_at DESC LIMIT 50").fetchall()
        events=conn.execute("SELECT * FROM paper_events ORDER BY id DESC LIMIT 100").fetchall()
    def rowdict(r):
        d=dict(r)
        raw=d.pop("preview_json", None)
        if raw is None:
            d["preview"]=None
            return d
        try:
            pv=json.loads(raw)
        except (ValueError, TypeError):
            pv={}
        d["preview"]=({k: pv[k] for k in _PAPER_PREVIEW_KEEP if k in pv}
                      if isinstance(pv, dict) else pv)
        return d
    def slim_detail(raw):
        try:
            detail=json.loads(raw)
        except (ValueError, TypeError):
            return None
        blob=json.dumps(detail, ensure_ascii=False)
        if len(blob.encode()) <= _PAPER_EVENT_DETAIL_MAX_BYTES:
            return detail
        keys=sorted(detail.keys()) if isinstance(detail, dict) else []
        return {"truncated": True, "detail_keys": keys, "detail_bytes": len(blob.encode())}
    realized=sum(float(r["realized_pnl"])-float(r["fees_paid"]) for r in all_positions)
    unrealized=0.0
    for r in open_rows:
        mark=float(r["last_price"] or r["entry"])
        sign=1.0 if r["side"]=="LONG" else -1.0
        unrealized += (mark-float(r["entry"])) * float(r["remaining_qty"]) * sign
    equity=_AI_CAPITAL_USDT+realized+unrealized
    # v2.0.0-p14：逐仓保证金占用（与开仓门的 free 同款定义）
    used_margin=_paper_used_margin(open_rows)
    free_margin=max(0.0, equity-used_margin)
    return {"exists":True,"mode":"paper","db_path":PAPER_DB_PATH,"has_position":bool(open_rows),
            "open_positions":[rowdict(r) for r in open_rows],"closed_positions":[rowdict(r) for r in closed],
            "signals":[{k: v for k, v in dict(r).items() if k != "payload_json"} for r in signal_rows],
            "events":[{**{k: v for k, v in dict(r).items() if k != "detail_json"},
                       "detail": slim_detail(r["detail_json"])} for r in events],
            "realized_pnl_usdt":round(realized,8),"unrealized_pnl_usdt":round(unrealized,8),
            "equity_usdt":round(equity,8),
            "used_margin_usdt":round(used_margin,8),
            "free_margin_usdt":round(free_margin,8),
            "margin_used_pct":round(used_margin/equity,6) if equity>0 else 0.0,
            "ai_capital_usdt":_AI_CAPITAL_USDT}


def _env_bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _dry_run_enabled() -> bool:
    """DRY_RUN 默认 true：只演练、不发单。设 false 才允许真发单。"""
    return _env_bool("DRY_RUN", True)


def _okx_key_set() -> str:
    """当前走哪个环境：由交易模式决定（v2.0.0-p15 起不再读 OKX_DEMO）。
    demo 模式用模拟盘密钥，live/paper 用实盘密钥；paper 不下单，返回 live
    只是只读调用的默认身份。两套密钥绝不混用、不回退。"""
    return "demo" if _TRADE_MODE == "demo" else "live"


def _okx_creds_for(mode: str) -> tuple[str, str, str]:
    """指定模式用的那套密钥。demo 只认模拟盘三件套，不全就返回空元组，
    绝不用实盘密钥代替；live/paper 只认实盘三件套。"""
    if mode == "demo":
        return (os.environ.get("OKX_DEMO_API_KEY", ""), os.environ.get("OKX_DEMO_API_SECRET", ""),
                os.environ.get("OKX_DEMO_API_PASSPHRASE", ""))
    return (os.environ.get("OKX_API_KEY", ""), os.environ.get("OKX_API_SECRET", ""),
            os.environ.get("OKX_API_PASSPHRASE", ""))


def _okx_creds() -> tuple[str, str, str]:
    """v2.0.0-p15：按当前交易模式取密钥（_okx_creds_for 的当前模式版）。
    模拟盘密钥不全时返回空元组，让服务拒绝下单——绝不用实盘密钥代替，
    避免两套密钥串环境（p12 的严格分离规则不变）。"""
    return _okx_creds_for(_TRADE_MODE)


def _live_trading_status() -> dict[str, Any]:
    """v2.0.0-p15：实盘门禁按交易模式走。

    paper → 只做模拟，不下单；demo → 要求模拟盘密钥齐全 + DRY_RUN=false，
    下单走 OKX 模拟盘环境；live → 要求实盘密钥齐全 + DRY_RUN=false，下单
    走真实 OKX。OKX_DEMO 环境变量不再决定环境，只在首次启动迁移默认时
    用一次。requested 读 _LIVE_ENABLED（模式的同步镜像）；本服务不实现提现。
    """
    requested = _LIVE_ENABLED
    dry_run = _dry_run_enabled()  # 阶段 6：未设置 DRY_RUN 时按 true 处理（默认只演练），与文档一致
    k, sec, pw = _okx_creds()
    base = {"exchange": "OKX", "live_trading_requested": requested, "dry_run": dry_run,
            "trade_mode": _TRADE_MODE,
            "okx_demo": _TRADE_MODE == "demo", "okx_key_set": _okx_key_set(),
            "live_trading_hard_locked": False}
    if not requested:
        why = "纸面模式，不下单" if _TRADE_MODE == "paper" else "实盘开关未开启，只做模拟"
        return {**base, "live_trading": False, "paper_only": True, "reason": why}
    if dry_run:
        return {**base, "live_trading": False, "paper_only": True,
                "reason": "环境变量 DRY_RUN=true，强制只演练；删掉它或设为 false 才能真下单"}
    if not (k and sec and pw):
        if _TRADE_MODE == "demo":
            why = "模拟盘密钥 OKX_DEMO_API_KEY/SECRET/PASSPHRASE 未齐全，仍按模拟跑（绝不用实盘密钥代替）"
        else:
            why = "实盘密钥 OKX_API_KEY/SECRET/PASSPHRASE 未齐全，仍按模拟跑"
        return {**base, "live_trading": False, "paper_only": True, "reason": why}
    return {**base, "live_trading": True, "paper_only": False,
            "reason": "实盘已开启：信号通过风控后自动在 OKX 下单"
                      + ("（OKX 模拟盘环境）" if _TRADE_MODE == "demo" else "")}


def _round_down_qty(qty: float, step: float) -> float:
    return math.floor(qty / step) * step


def _build_order_preview(payload: dict[str, Any], *, risk_usdt: Optional[float] = None,
                         cost_rate: float = 0.0, max_notional: Optional[float] = None,
                         target_leverage: Optional[float] = None,
                         enforce_leverage_cap: bool = True) -> dict[str, Any]:
    """按 OKX USDT 线性永续合约规则计算纸面仓位；quantity 统一为基础币数量。

    默认（实盘与演练入口）：按风险预算算名义价值，所需杠杆超过 MAX_LEVERAGE
    （20x）时拒绝。target_leverage 给定且 enforce_leverage_cap=False 时
    （仅模拟盘 v2.0.0-p7）：名义价值直接 = 目标杠杆 × 权益，单笔风险 =
    名义价值 × 止损距离，不再按风险预算反推、也不做杠杆上限拒绝。"""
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
    if rr < 2.0 - 1e-9: return {"ok": False, "paper_only": True, "symbol": symbol, "reason": f"盈亏比 {rr:.2f} < 1:2"}
    risk = equity * RISK_PER_TRADE
    if risk_usdt is not None:  # 阶段 2：只允许比 4% 更小
        risk = min(risk, risk_usdt)
    # 阶段 2：把往返手续费+滑点算进单笔亏损，打到止损时总亏损不超过预算
    loss_frac = stop_frac + cost_rate * (entry + stop) / entry
    if target_leverage is not None:
        # v2.0.0-p7 模拟盘：看准了直接按目标杠杆定名义价值；风险是算出来的结果
        nominal = target_leverage * equity
    else:
        nominal = risk/loss_frac if stop_frac else 0.0
    if max_notional is not None:
        nominal = min(nominal, max_notional)
    if target_leverage is not None:
        risk = nominal * loss_frac
    ctval, lot, minsz = rules["ctVal"], rules["lotSz"], rules["minSz"]
    if rules["ctValCcy"] not in (rules.get("baseCcy"), symbol[:-4], "", "USDT"):
        return {"ok": False, "paper_only": True, "symbol": symbol, "reason": f"合约面值币种 {rules['ctValCcy']} 与基础币 {rules.get('baseCcy')} 不一致，拒绝错误估算"}
    contract_value_usdt = ctval * entry
    contracts = math.floor((nominal / contract_value_usdt) / lot + 1e-10) * lot if contract_value_usdt > 0 else 0
    if contracts < minsz:
        return {"ok": False, "paper_only": True, "symbol": symbol, "reason": f"按 {risk / equity:.2%} 风险计算合约张数 {contracts:g} 低于 OKX 最小张数 {minsz:g}"}
    qty = contracts * ctval
    notional = qty * entry
    leverage_needed = notional / equity
    if enforce_leverage_cap and leverage_needed > MAX_LEVERAGE:
        return {"ok": False, "paper_only": True, "symbol": symbol, "reason": f"所需杠杆 {leverage_needed:.2f}x 超过上限 {MAX_LEVERAGE}x"}
    tp1_contracts = math.floor((contracts/2)/lot)*lot
    if tp1_contracts < minsz:
        return {"ok": False, "paper_only": True, "symbol": symbol, "reason": "合约张数太少，无法按最小步长拆分 TP1 半仓"}
    return {"ok":True,"paper_only":not _live_trading_status()["live_trading"],"symbol":symbol,"side":side,"exchange_side":binance_side,
            "exchange":"OKX","instId":rules["instId"],"entry":entry,"stop":stop,"tp1":tp1,"tp2":tp2,
            "equity_usdt":equity,"ai_capital_usdt":_AI_CAPITAL_USDT,"capital_capped":bool(eq_req and eq_req>_AI_CAPITAL_USDT),
            "risk_usdt":round(risk,6),"stop_distance_pct":round(stop_frac*100,4),"reward_risk":round(rr,2),
            "nominal_usdt":round(nominal,4),"quantity":qty,"base_quantity":qty,"contracts":contracts,
            "contract_value":ctval,"contract_value_currency":rules["ctValCcy"],"lot_size":lot,"min_contracts":minsz,
            "notional_usdt":round(notional,4),"tp1_quantity":tp1_contracts*ctval,
            "tp2_quantity":round(qty-tp1_contracts*ctval,12),
            # v2.0.0-p20：目标杠杆定仓时 preview 杠杆记目标杠杆本身（名义可能
            # 被可用保证金上限压到杠杆×权益以下），保证金=名义/杠杆与强平价一致
            "leverage":target_leverage if target_leverage is not None else max(1,math.ceil(leverage_needed)),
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
    if _TRADE_MODE == "demo":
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


def _okx_perm_problem(cfg_row: dict[str, Any]) -> Optional[str]:
    """阶段 6：API Key 不允许带提现权限。读不到权限字段时无法确认，同样拒绝。"""
    perm = str((cfg_row or {}).get("perm") or "").lower()
    if not perm:
        return "无法确认 OKX API Key 的权限（账户配置里没有 perm 字段），按安全原则拒绝实盘"
    if "withdraw" in perm:
        return "该 OKX API Key 带有提现权限，拒绝实盘；请新建只有“读取 + 交易”权限的 Key 并替换"
    return None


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
        perm_problem = _okx_perm_problem(cfg["data"][0])
        if perm_problem:
            return fail(perm_problem)
        ls_mode = cfg["data"][0].get("posMode") == "long_short_mode"
        pos = _okx_call("GET", "/api/v5/account/positions", {"instType": "SWAP"})
        if pos.get("code") != "0":
            return fail("读取 OKX 持仓失败，不开新单：" + _okx_err(pos))
        open_pos = [x for x in pos.get("data", []) if abs(float(x.get("pos") or 0)) > 0]
        open_symbols = [x.get("instId") for x in open_pos]
        if inst in open_symbols:
            return fail(f"OKX 账户已有 {inst} 持仓，禁止同币重复开仓")
        if len(open_pos) >= MAX_OPEN_POSITIONS:
            return fail(f"OKX 账户已有 {len(open_pos)} 个持仓，达到上限 {MAX_OPEN_POSITIONS}，不开新单")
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
        # v2.0.0-p12：保护单全部挂好后记一条实盘仓记录（监控靠它找回在管仓）。
        # 表写失败不影响已成交的仓（仓已在 OKX 上受保护），只记下错误请人工核对；
        # 注意：记录丢了的仓监控会当成“表里没有”而跳过，永远不会被阶梯保护。
        record_error = None
        try:
            _paper_init()
            with _paper_connect() as conn:
                _live_record_open(conn, signal_id, symbol, inst, preview["side"], avg_px,
                                  float(preview["stop"]), float(preview["tp1"]), float(preview["tp2"]),
                                  filled, algo_ids, _f(preview.get("atr")),
                                  abs(avg_px - float(preview["stop"])))
                conn.commit()
        except Exception as exc:
            record_error = f"{type(exc).__name__}: {exc}"
        return {"executed": True, "sent_to_exchange": True, "live_trading": True,
                "exchange": "OKX", "instId": inst, "side": preview["side"], "ord_id": ord_id,
                "filled_contracts": filled, "avg_fill_price": avg_px, "entry_fee_usdt": fee_paid, "leverage": lever,
                "stop": preview["stop"], "tp1": preview["tp1"], "tp2": preview["tp2"],
                "algo_ids": algo_ids, "okx_demo": _TRADE_MODE == "demo",
                "live_position_recorded": record_error is None, "live_record_error": record_error,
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
app = FastAPI(title="NEXUS QUANT", version=VERSION)


# ---------------------------------------------------------------- v1.8.3 修复
# 1) 内置模拟仓引擎：服务自己每 N 秒跑一次 _paper_engine_cycle()，
#    不再依赖外部 Worker / PAPER_ENGINE_TOKEN。PAPER_ENGINE_AUTORUN=false 可关闭。
# 2) 恢复 GET /（看板）、/health、/settings（v1.8.2 误删，dashboard.html 仍在调用）。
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
        # v2.0.0-p12：实盘阶梯保护监控随模拟盘一起跑；监控内部已做开关/
        # DRY_RUN 门禁和异常兜底，这里再包一层，绝不能把线程带死。
        try:
            lres = _live_ladder_cycle()
            _LIVE_LADDER_STATE.update(last_ok=bool(lres.get("ok")), last_error=lres.get("error"),
                                      last_actions=lres.get("actions", []))
        except Exception as exc:
            _LIVE_LADDER_STATE.update(last_ok=False, last_error=f"{type(exc).__name__}: {exc}")
        _LIVE_LADDER_STATE["last_run"] = _now_iso()
        time.sleep(interval)


@app.on_event("startup")
def _start_paper_engine() -> None:
    _load_trade_mode()
    _load_ai_capital()
    if _env_bool("PAPER_ENGINE_AUTORUN", True) and not _ENGINE_STATE["running"]:
        threading.Thread(target=_engine_loop, name="paper-engine", daemon=True).start()


def _db_persistent() -> bool:
    return bool(DATABASE_URL) or not str(PAPER_DB_PATH).startswith("/tmp/")


def _paper_db_connected() -> bool:
    try:
        with _paper_connect() as conn:
            conn.execute("SELECT 1").fetchone()
        return True
    except Exception:
        return False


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


def _compute_health() -> dict[str, Any]:
    """现场算 /health。唯一贵的操作是对 Supabase 的 SELECT 1（_paper_db_connected）。"""
    st = _live_trading_status()
    return {"ok": True, "version": VERSION, "mode": "paper_or_live_switchable",
            "signal_engine": {"name": "v2.0-phase1", "gate_enabled": _env_bool("SIGNAL_V2_GATE", True),
                              "min_score": signal_engine.min_score()},
            "risk_engine": {"name": "v2.0-phase2", "enabled": risk_engine.enabled(), "applies_to": "paper"},
            "live_trading": bool(st.get("live_trading", False)), "live": st,
            "paper_engine": dict(_ENGINE_STATE),
            "live_ladder": dict(_LIVE_LADDER_STATE),
            "live_ladder_on": _live_ladder_on(),
            "strategy_lab": {"name": "v2.0-phase5", "enabled": _env_bool("STRATEGY_LAB", True),
                             "running": _LAB["running"], "last_scan": _LAB["last_scan"], "last_error": _LAB["last_error"]},
            "entries_halted": _ENTRIES_HALTED,
            "paper_db_persistent": _db_persistent(), "paper_db_connected": _paper_db_connected(), "paper_db_backend": "postgresql" if DATABASE_URL else "sqlite", "paper_db_path": ("Supabase PostgreSQL" if DATABASE_URL else PAPER_DB_PATH),
            "checked_at": _now_iso(), "cached": False, "cache_age_seconds": 0.0}


@app.get("/health")
def health() -> dict[str, Any]:
    """读接口。60 秒内返回快照，过期现场重算（同款于 /signals、/paper）。"""
    now = time.time()
    with _HEALTH_CACHE_LOCK:
        data = _HEALTH_CACHE["data"]
        if data is not None and now - _HEALTH_CACHE["at"] < HEALTH_CACHE_TTL_SECONDS:
            out = dict(data)
            out["cached"] = True
            out["cache_age_seconds"] = round(now - _HEALTH_CACHE["at"], 1)
            return out
    resp = _compute_health()
    with _HEALTH_CACHE_LOCK:
        _HEALTH_CACHE.update(at=time.time(), data=resp)
    return resp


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
    _persist_ai_capital()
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


def _compute_signals() -> dict[str, Any]:
    """实时跑两路检查，返回统一信号列表。默认只读信号，不下单。

    v2.0.0-p8：本函数是现场算的完整实现（不是路由）；读接口 /signals() 在它外面包了一层
    60 秒快照缓存。现场算一次要 6~17 秒（OKX K 线 + Telegram 解析），
    看板每 60 秒刷一次，等的就是这一项。
    """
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
        "cached": False,
        "cache_age_seconds": 0.0,
        "rules": {
            "risk_per_trade": f"实盘：本金的 {RISK_PER_TRADE:.0%}；模拟盘高分信号按目标杠杆定仓（见 paper_rules）",
            "max_open_positions": MAX_OPEN_POSITIONS,
            "max_paper_positions": MAX_PAPER_POSITIONS,
            "max_leverage": MAX_LEVERAGE,
            "trend": f"OKX 在线 USDT 线性永续动态币池；1h/4h 同向，摆动止损，RR >= 1:2；做多要求 BTC 配合",
            "telegram": "只做过滤/否决和共振，不单独触发开单；观望得 0 分，派发做空拦截多单",
            "paper_only": live["paper_only"],
            "paper_rules": "模拟盘最多 6 个同时持仓（同币不重复）；评分 >=80 目标 20x、70~80 目标 10x、低于 70 按风险预算算仓；单笔风险 = 目标杠杆 × 止损距离",
            "live_rules": f"实盘：最多 {MAX_OPEN_POSITIONS} 个持仓，杠杆上限 {MAX_LEVERAGE}x，单笔风险本金 {RISK_PER_TRADE:.0%}，同币不重复",
        },
        "elapsed_seconds": round(time.time() - started, 2),
    }
    return resp


# ---------------------------------------------------------------- v2.0.0-p8：读接口快照缓存
# 只让“看”的变快，不改任何交易行为。/signals 现场算要 6~17 秒，/paper
# 每次读库拼 130KB+ 的 JSON；看板每 60 秒自动刷一次，等的就是这两项。
# 策略：第一次现场算并存快照，TTL（60 秒）内直接返回快照；过期重新算。
# /health 同理：唯一贵的操作是对 Supabase 的 SELECT 1（_paper_db_connected），
# 线上约 2.2 秒；看板主刷新每 60 秒拉一次 /health，TTL 取 60 秒、最长只信
# 90 秒。TTL 不能取 30 秒：缓存时间戳在现场算完（约 2.2 秒）才打，主刷新
# 到达时快照年龄约 58 秒，TTL 30 会每次都重算，等于没缓存；60 秒正好让
# 主刷新 3 次里命中 2 次，且数据最多旧 60 秒，仍在 90 秒上限内。
# 快照最长只信 180 秒——TTL 60 秒 < 180 秒，所以过期数据永远不会被返回；
# 现场重算本身不抛错（fetch_trend/fetch_telegram 内部已把失败写进返回体，
# _paper_snapshot 失败时 /paper 走原来的 error 返回体）。
SIGNALS_CACHE_TTL_SECONDS = 60
SIGNALS_CACHE_MAX_STALE_SECONDS = 180
PAPER_CACHE_TTL_SECONDS = 60
PAPER_CACHE_MAX_STALE_SECONDS = 180
_SIGNALS_CACHE: dict[str, Any] = {"at": 0.0, "data": None}
_SIGNALS_CACHE_LOCK = threading.Lock()
_PAPER_CACHE: dict[str, Any] = {"at": 0.0, "data": None}
_PAPER_CACHE_LOCK = threading.Lock()
HEALTH_CACHE_TTL_SECONDS = 60
HEALTH_CACHE_MAX_STALE_SECONDS = 90
_HEALTH_CACHE: dict[str, Any] = {"at": 0.0, "data": None}
_HEALTH_CACHE_LOCK = threading.Lock()


@app.get("/signals")
def signals() -> dict[str, Any]:
    """统一信号列表（读接口）。60 秒内返回快照，过期现场重算。"""
    now = time.time()
    with _SIGNALS_CACHE_LOCK:
        data = _SIGNALS_CACHE["data"]
        if data is not None and now - _SIGNALS_CACHE["at"] < SIGNALS_CACHE_TTL_SECONDS:
            out = dict(data)
            out["cached"] = True
            out["cache_age_seconds"] = round(now - _SIGNALS_CACHE["at"], 1)
            # webhook 最近 20 条是便宜的实时数据，刷新它不等快照过期
            out["webhook"] = {"source": "trend-workbench-direct",
                              "candidates": list(_WEBHOOK_CANDIDATES),
                              "count": len(_WEBHOOK_CANDIDATES)}
            return out
    resp = _compute_signals()
    with _SIGNALS_CACHE_LOCK:
        _SIGNALS_CACHE.update(at=time.time(), data=resp)
    return resp


def _log_risk_reject(signal_id: str, symbol: str, direction: str, reason: Optional[str]) -> None:
    try:
        with _paper_connect() as conn:
            _paper_event(conn, signal_id, "RISK_REJECTED",
                         {"symbol": symbol, "direction": direction, "reason": reason})
            conn.commit()
    except Exception:
        pass


def _log_validation_reject(signal_id: str, symbol: str, direction: str, reason: Optional[str]) -> None:
    """p18：工作台信号在校验阶段（BTC 不配合 / 趋势不同向 / 盈亏比 / 价格偏离…）被拒，以前不留痕，
    开单漏斗看不到这一段。写失败不影响响应。"""
    try:
        _paper_init()
        with _paper_connect() as conn:
            _paper_event(conn, signal_id, "SIGNAL_VALIDATION_REJECTED",
                         {"symbol": symbol, "direction": direction, "reason": reason})
            conn.commit()
    except Exception:
        pass


def _log_gate_reject(signal_id: str, symbol: str, direction: str, gate: dict[str, Any]) -> None:
    """v2 门槛拒绝也留痕（paper_events，无需改表），供阶段 4 复盘使用。写失败不影响响应。"""
    try:
        _paper_init()
        with _paper_connect() as conn:
            _paper_event(conn, signal_id, "SIGNAL_GATE_REJECTED", json.loads(json.dumps(
                {"symbol": symbol, "direction": direction, "reason": gate.get("reason"),
                 "score": gate.get("score"), "liquidity": gate.get("liquidity")}, default=str)))
            conn.commit()
    except Exception:
        pass


@app.get("/risk")
def risk_status() -> dict[str, Any]:
    """阶段 2：模拟盘当前风险占用与限制（只读）。"""
    try:
        limits = dict(risk_engine.config())
        limits["live_ladder_on"] = 1.0 if _live_ladder_on() else 0.0
        return {"ok": True, "enabled": risk_engine.enabled(), "applies_to": "paper",
                "state": _risk_state(), "limits": limits}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


_BACKTEST: dict[str, Any] = {"running": False, "progress": None, "error": None}
_BACKTEST_LOCK = threading.Lock()


def _backtest_job(symbols: list[str], days: int, capital: float) -> None:
    try:
        report = backtest_v2.run_live(symbols, days, capital,
                                      progress=lambda m: _BACKTEST.update(progress=m))
        if not report.get("ok"):
            _BACKTEST["error"] = report.get("reason")
            return
        _BACKTEST["report"] = report
        _paper_init()
        with _paper_connect() as conn:  # 存进现有事件表，重启后还在，不改表结构
            _paper_event(conn, None, "BACKTEST_REPORT", report)
            conn.commit()
    except Exception as exc:
        _BACKTEST["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        _BACKTEST.update(running=False, progress=None)


@app.post("/backtest/run")
def backtest_run(payload: dict = Body(...), x_admin_token: Optional[str] = Header(default=None)):
    """阶段 3：后台跑回测（需管理令牌，同时只跑一个）。不下单、不改任何参数。"""
    token = _admin_token()
    if not token:
        return JSONResponse(status_code=503, content={"ok": False, "reason": "NEXUS_ADMIN_TOKEN 未配置"})
    if not x_admin_token or not hmac.compare_digest(x_admin_token, token):
        return JSONResponse(status_code=401, content={"ok": False, "reason": "管理令牌不正确"})
    try:
        raw = (payload or {}).get("symbols") or backtest_v2.DEFAULT_SYMBOLS
        if not isinstance(raw, list):
            raise ValueError
        symbols = list(dict.fromkeys(market_router.normalize_symbol(x) for x in raw))
        days = int((payload or {}).get("days") or 180)
    except (TypeError, ValueError):
        return JSONResponse(status_code=400, content={"ok": False, "reason": "symbols 须为数组，days 须为整数"})
    if not 1 <= len(symbols) <= 5 or not 60 <= days <= 365:
        return JSONResponse(status_code=400, content={"ok": False, "reason": "最多 5 个币，天数 60~365（512MB 实例限制）"})
    with _BACKTEST_LOCK:
        if _BACKTEST["running"]:
            return JSONResponse(status_code=409, content={"ok": False, "reason": "已有回测在运行"})
        _BACKTEST.update(running=True, progress="排队", error=None)
    threading.Thread(target=_backtest_job, args=(symbols, days, _AI_CAPITAL_USDT),
                     name="backtest", daemon=True).start()
    return {"ok": True, "started": True, "symbols": symbols, "days": days, "capital_usdt": _AI_CAPITAL_USDT}


@app.get("/backtest/report")
def backtest_report() -> dict[str, Any]:
    report = _BACKTEST.get("report")
    if report is None:
        try:
            _paper_init()
            with _paper_connect() as conn:
                row = conn.execute("SELECT detail_json FROM paper_events WHERE event='BACKTEST_REPORT' ORDER BY id DESC LIMIT 1").fetchone()
            report = json.loads(row["detail_json"]) if row else None
        except Exception:
            report = None
    return {"running": _BACKTEST["running"], "progress": _BACKTEST["progress"],
            "error": _BACKTEST["error"], "report": report}


def _diagnose_job(capital: float) -> None:
    try:
        rep = backtest_v2.diagnose_live(backtest_v2.DEFAULT_SYMBOLS, 180, capital,
                                        progress=lambda m: _BACKTEST.update(progress=m))
        if not rep.get("ok"):
            _BACKTEST["diagnose_error"] = rep.get("reason")
            return
        _BACKTEST["diagnose"] = rep
        _paper_init()
        with _paper_connect() as conn:
            _paper_event(conn, None, "DIAGNOSE_REPORT", rep)
            conn.commit()
    except Exception as exc:
        _BACKTEST["diagnose_error"] = f"{type(exc).__name__}: {exc}"
    finally:
        _BACKTEST.update(running=False, progress=None)


@app.post("/backtest/diagnose")
def backtest_diagnose(x_admin_token: Optional[str] = Header(default=None)):
    """诊断：评分策略 vs 随机方向/反向 + 信号后收益。需管理令牌；只出报告。"""
    token = _admin_token()
    if not token:
        return JSONResponse(status_code=503, content={"ok": False, "reason": "NEXUS_ADMIN_TOKEN 未配置"})
    if not x_admin_token or not hmac.compare_digest(x_admin_token, token):
        return JSONResponse(status_code=401, content={"ok": False, "reason": "管理令牌不正确"})
    with _BACKTEST_LOCK:
        if _BACKTEST["running"]:
            return JSONResponse(status_code=409, content={"ok": False, "reason": "已有回测在运行"})
        _BACKTEST.update(running=True, progress="排队", diagnose_error=None)
    threading.Thread(target=_diagnose_job, args=(_AI_CAPITAL_USDT,), name="diagnose", daemon=True).start()
    return {"ok": True, "started": True}


@app.get("/backtest/diagnose-report")
def backtest_diagnose_report() -> dict[str, Any]:
    rep = _BACKTEST.get("diagnose")
    if rep is None:
        try:
            _paper_init()
            with _paper_connect() as conn:
                row = conn.execute("SELECT detail_json FROM paper_events WHERE event='DIAGNOSE_REPORT' ORDER BY id DESC LIMIT 1").fetchone()
            rep = json.loads(row["detail_json"]) if row else None
        except Exception:
            rep = None
    return {"running": _BACKTEST["running"], "progress": _BACKTEST["progress"],
            "error": _BACKTEST.get("diagnose_error"), "report": rep}


def _screener_job(symbols: list[str], days: int) -> None:
    try:
        rep = screener.run(symbols, days, progress=lambda m: _BACKTEST.update(progress=m))
        if not rep.get("ok"):
            _BACKTEST["screener_error"] = rep.get("reason")
            return
        _BACKTEST["screener"] = rep
        _paper_init()
        with _paper_connect() as conn:
            _paper_event(conn, None, "SCREENER_REPORT", rep)
            conn.commit()
    except Exception as exc:
        _BACKTEST["screener_error"] = f"{type(exc).__name__}: {exc}"
    finally:
        _BACKTEST.update(running=False, progress=None)


def _screener_history(limit: int = 10) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        _paper_init()
        with _paper_connect() as conn:
            rows = conn.execute("SELECT detail_json FROM paper_events WHERE event='SCREENER_REPORT' ORDER BY id DESC LIMIT ?",
                                (limit,)).fetchall()
        for r in rows:
            d = json.loads(r["detail_json"])
            out.append({"generated_at": d.get("generated_at"), "definition_hash": d.get("definition_hash"),
                        "days": d.get("days"), "passed": (d.get("verdict") or {}).get("passed"),
                        "text": (d.get("verdict") or {}).get("text")})
    except Exception:
        pass
    return out


@app.post("/screener/run")
def screener_run(payload: dict = Body(default={}), x_admin_token: Optional[str] = Header(default=None)):
    """候选筛选器（只出报告）：三个事先写死的候选，不带止损止盈，毛收益 vs 成本。需管理令牌。
    规则写死、不接受参数调整；每跑一次都会留档，重复运行会在返回里提醒（同一段历史反复跑等于调参）。"""
    denied = _admin_denied(x_admin_token)
    if denied:
        return denied
    if not screener.frozen_ok():
        return JSONResponse(status_code=500, content={"ok": False, "reason": "筛选器规则与冻结值不一致，拒绝运行"})
    try:
        days = int((payload or {}).get("days") or 365)
        raw = (payload or {}).get("symbols")
        if raw is not None and not isinstance(raw, list):
            raise ValueError
        symbols = [market_router.normalize_symbol(x) for x in raw] if raw else \
            [u["symbol"] for u in market_router.get_liquid_universe()][:20]
    except (TypeError, ValueError):
        return JSONResponse(status_code=400, content={"ok": False, "reason": "symbols 须为数组，days 须为整数"})
    except Exception as exc:
        return JSONResponse(status_code=502, content={"ok": False, "reason": f"取币池失败：{type(exc).__name__}"})
    symbols = list(dict.fromkeys(symbols))
    if not 150 <= days <= 365 or not 10 <= len(symbols) <= 30:
        return JSONResponse(status_code=400, content={"ok": False, "reason": "天数 150~365，币 10~30 个（512MB 实例限制；跨币种动量至少要 10 个币）"})
    with _BACKTEST_LOCK:
        if _BACKTEST["running"]:
            return JSONResponse(status_code=409, content={"ok": False, "reason": "已有回测在运行"})
        _BACKTEST.update(running=True, progress="排队", screener_error=None)
    prior = len(_screener_history(50))
    threading.Thread(target=_screener_job, args=(symbols, days), name="screener", daemon=True).start()
    out = {"ok": True, "started": True, "run_number": prior + 1, "symbols": len(symbols), "days": days}
    if prior:
        out["warning"] = f"这是第 {prior + 1} 次运行。规则已冻结，重复在同一段历史上跑不会产生新证据，只会增加“看到想要结果”的机会。"
    return out


@app.get("/screener/report")
def screener_report() -> dict[str, Any]:
    rep = _BACKTEST.get("screener")
    hist = _screener_history()
    if rep is None and hist:
        try:
            with _paper_connect() as conn:
                row = conn.execute("SELECT detail_json FROM paper_events WHERE event='SCREENER_REPORT' ORDER BY id DESC LIMIT 1").fetchone()
            rep = json.loads(row["detail_json"]) if row else None
        except Exception:
            rep = None
    return {"running": _BACKTEST["running"], "progress": _BACKTEST["progress"],
            "error": _BACKTEST.get("screener_error"), "report": rep, "history": hist,
            "definition_hash": screener.DEFINITION_HASH, "frozen_ok": screener.frozen_ok()}


@app.get("/review")
def review_status() -> dict[str, Any]:
    """阶段 4：模拟盘复盘（只读），附上次参数对照结果。"""
    try:
        return {**_review_report(), "validation": _BACKTEST.get("validation"),
                "validating": _BACKTEST["running"], "validation_error": _BACKTEST.get("validation_error")}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _validate_job(param: str, suggested: float, capital: float) -> None:
    try:
        res = backtest_v2.validate_live(backtest_v2.DEFAULT_SYMBOLS, 180, capital, param, suggested,
                                        progress=lambda m: _BACKTEST.update(progress=m))
        if not res.get("ok"):
            _BACKTEST["validation_error"] = res.get("reason")
            return
        _BACKTEST["validation"] = res
        _paper_init()
        with _paper_connect() as conn:
            _paper_event(conn, None, "PARAM_VALIDATION", res)
            conn.commit()
    except Exception as exc:
        _BACKTEST["validation_error"] = f"{type(exc).__name__}: {exc}"
    finally:
        _BACKTEST.update(running=False, progress=None)


@app.post("/review/validate")
def review_validate(payload: dict = Body(...), x_admin_token: Optional[str] = Header(default=None)):
    """对一条参数建议做 180 天回测对照（需管理令牌）。只出结果，不改参数。"""
    token = _admin_token()
    if not token:
        return JSONResponse(status_code=503, content={"ok": False, "reason": "NEXUS_ADMIN_TOKEN 未配置"})
    if not x_admin_token or not hmac.compare_digest(x_admin_token, token):
        return JSONResponse(status_code=401, content={"ok": False, "reason": "管理令牌不正确"})
    param = (payload or {}).get("param")
    value = _f((payload or {}).get("suggested"))
    bounds = ({**review_engine.TUNABLE, **review_engine.LADDER_VALIDATE}.get(param)) if isinstance(param, str) else None
    if not bounds or value is None or not bounds[0] <= value <= bounds[1]:
        return JSONResponse(status_code=400, content={"ok": False, "reason": "参数名或数值超出允许范围"})
    with _BACKTEST_LOCK:
        if _BACKTEST["running"]:
            return JSONResponse(status_code=409, content={"ok": False, "reason": "已有回测在运行"})
        _BACKTEST.update(running=True, progress="排队", validation_error=None, validation=None)
    threading.Thread(target=_validate_job, args=(param, value, _AI_CAPITAL_USDT),
                     name="validate", daemon=True).start()
    return {"ok": True, "started": True}


# ================================================================ 阶段 5/6：策略竞争 · 自动淘汰 · 晋级 · 实盘安全
# 只有 _lab_open / _emergency_close_paper 会写模拟账本；只有 _emergency_close_live 会碰 OKX（且只平仓、不开仓）。
_LAB: dict[str, Any] = {"running": False, "last_bar": None, "last_scan": None, "last_result": None,
                        "last_error": None, "backtest_report": None}
_STATE_FIELDS = ("status", "reason", "updated_at", "approved_at", "approved_note")


def _admin_denied(x_admin_token: Optional[str]):
    token = _admin_token()
    if not token:
        return JSONResponse(status_code=503, content={"ok": False, "reason": "NEXUS_ADMIN_TOKEN 未配置"})
    if not x_admin_token or not hmac.compare_digest(x_admin_token, token):
        return JSONResponse(status_code=401, content={"ok": False, "reason": "管理令牌不正确"})
    return None


def _lab_slippage() -> float:
    return risk_engine.config()["slippage_per_side"]


def _strategy_trades() -> dict[str, list[dict[str, Any]]]:
    """已平仓的模拟仓按策略归类（只含模拟盘；没有风险预算记录的老仓不计）。"""
    _paper_init()
    with _paper_connect() as conn:
        rows = conn.execute("""SELECT p.*, s.payload_json FROM paper_positions p
            LEFT JOIN paper_signals s ON s.signal_id=p.signal_id
            WHERE p.status='CLOSED' ORDER BY p.id DESC LIMIT 2000""").fetchall()
    out: dict[str, list[dict[str, Any]]] = {n: [] for n in strategy_lab.ALL}
    for r in rows:
        try:
            rec = review_engine.trade_record(dict(r), json.loads(r["preview_json"] or "{}"),
                                             json.loads(r["payload_json"] or "{}"))
        except (ValueError, TypeError, KeyError):
            rec = None
        if rec:
            out.setdefault(rec["strategy"], []).append(rec)
    return out


def _strategy_states() -> dict[str, dict[str, Any]]:
    _paper_init()
    with _paper_connect() as conn:
        rows = conn.execute("SELECT * FROM strategy_state").fetchall()
    st = {n: {k: None for k in _STATE_FIELDS} | {"status": strategy_lab.ACTIVE} for n in strategy_lab.ALL}
    for r in rows:
        if r["strategy"] in st:
            st[r["strategy"]] = {k: r[k] for k in _STATE_FIELDS}
    return st


def _set_strategy_state(name: str, status: str, reason: Optional[str] = None,
                        note: Optional[str] = None, event: str = "STRATEGY_STATE") -> None:
    _paper_init()
    now = _now_iso()
    approved_at = now if status == strategy_lab.CANDIDATE else None
    with _paper_connect() as conn:
        if conn.execute("SELECT 1 FROM strategy_state WHERE strategy=?", (name,)).fetchone():
            conn.execute("UPDATE strategy_state SET status=?,reason=?,updated_at=?,approved_at=?,approved_note=? WHERE strategy=?",
                         (status, reason, now, approved_at, note if approved_at else None, name))
        else:
            conn.execute("INSERT INTO strategy_state(strategy,status,reason,updated_at,approved_at,approved_note) VALUES(?,?,?,?,?,?)",
                         (name, status, reason, now, approved_at, note if approved_at else None))
        _paper_event(conn, None, event, {"strategy": name, "status": status, "reason": reason, "note": note})
        conn.commit()


def _backtest_evidence() -> dict[str, Optional[dict[str, Any]]]:
    """晋级用的回测证据。四个新策略来自策略回测；workbench 沿用阶段 3 评分回测的“当前参数”样本外结论。"""
    ev: dict[str, Optional[dict[str, Any]]] = {n: None for n in strategy_lab.ALL}
    lab = _LAB.get("backtest_report")
    if lab is None:
        try:
            _paper_init()
            with _paper_connect() as conn:
                row = conn.execute("SELECT detail_json FROM paper_events WHERE event='STRATEGY_BACKTEST_REPORT' ORDER BY id DESC LIMIT 1").fetchone()
            lab = json.loads(row["detail_json"]) if row else None
        except Exception:
            lab = None
    for n, v in ((lab or {}).get("strategies") or {}).items():
        if n in ev:
            ev[n] = {"passed": bool(v.get("passed")), "result": v.get("result"), "generated_at": lab.get("generated_at")}
    try:
        rep = backtest_report().get("report") or {}
        verdict = ((rep.get("current_params") or {}).get("verdict")) or None
        if verdict:
            ev[strategy_lab.LEGACY] = {"passed": bool(verdict.get("passed")), "result": verdict.get("result"),
                                       "generated_at": rep.get("generated_at")}
    except Exception:
        pass
    return ev


def _strategies_report() -> dict[str, Any]:
    trades, states, ev = _strategy_trades(), _strategy_states(), _backtest_evidence()
    slip, rows = _lab_slippage(), []
    live_min = market_router.liquidity_live_min()
    for n in strategy_lab.ALL:
        allt = trades.get(n, [])
        s = strategy_lab.stats(allt, _AI_CAPITAL_USDT, slip, live_min)  # 全部交易，薄币多扣滑点
        s_liq = strategy_lab.stats(strategy_lab.liquid_only(allt, live_min), _AI_CAPITAL_USDT, slip, live_min)
        # 晋级只看实盘流动性档以内的交易：薄币上赚的钱不能当成“实盘也能赚”的证据
        rows.append({"strategy": n, "label": strategies.NAMES.get(n, "本地工作台信号"), **states[n], "stats": s,
                     "stats_liquid": s_liq, "thin_trades": s["trades"] - s_liq["trades"],
                     "backtest": ev[n], "promotion": strategy_lab.promotion_checks(s_liq, ev[n], states[n]["status"])})
    return {"ok": True, "criteria": strategy_lab.criteria(), "pause_rules": strategy_lab.pause_rules(),
            "strategies": rows,
            "lab": {k: _LAB[k] for k in ("running", "last_scan", "last_result", "last_error")},
            "notes": ["这些门槛是最低验收线，不是盈利保证；100 笔的统计置信度有限，请同时看“平均 R 的 95% 下界”。",
                      "所有策略共用同一个模拟账本和 5 个仓位，已平仓笔数少的策略优先拿仓位。",
                      "LIVE_CANDIDATE 只是候选名单：实盘开关仍由你人工开启，策略竞争本身永远只开模拟仓。"]}


def _strategy_autopause() -> list[dict[str, Any]]:
    """自动淘汰：连续亏损 / 近期 PF 过低 / 回撤超限 → 暂停，只能人工恢复。恢复后只看恢复之后的新交易。"""
    trades, states, changed = _strategy_trades(), _strategy_states(), []
    for n in strategy_lab.ALL:
        st = states[n]
        if st["status"] == strategy_lab.PAUSED:
            continue
        rows = trades.get(n, [])
        if st["status"] == strategy_lab.ACTIVE and st["updated_at"]:
            rows = [t for t in rows if str(t.get("closed_at") or "") > st["updated_at"]]
        reason = strategy_lab.pause_reason(rows, _AI_CAPITAL_USDT, _lab_slippage(), market_router.liquidity_live_min())
        if reason:
            _set_strategy_state(n, strategy_lab.PAUSED, "自动淘汰：" + reason, event="STRATEGY_PAUSED")
            changed.append({"strategy": n, "reason": reason})
    return changed


# ---------------------------------------------------------------- 开仓前的统一拦截
def _entries_blocked() -> Optional[str]:
    """任何新开仓（工作台信号、策略竞争、实盘）之前都要过这一关。返回原因或 None。"""
    if _ENTRIES_HALTED:
        return "已手动停止新开仓（/halt）；已有持仓照常管理"
    if not _paper_db_connected():
        return "数据库连接异常，停止新开仓"
    try:
        if not market_router.get_tickers():
            return "OKX 行情为空，停止新开仓"
    except Exception as exc:
        return f"OKX 行情异常，停止新开仓：{type(exc).__name__}"
    return None


def _live_promotion_problem(strategy: str) -> Optional[str]:
    """实盘只接受人工批准过的候选策略。LIVE_REQUIRE_APPROVED=false 可关闭（不建议）。

    v2.0.0-p21（用户 2026-12-11 决定：模拟盘和纸面一样门槛）：demo 模式
    是 OKX 模拟盘假钱，不查晋级批准，与纸面同门槛（webhook 的 v2 评分门
    本来就与纸面共用同一套）。live 模式照旧只接受已批准候选。"""
    if _TRADE_MODE == "demo":
        return None
    if not _env_bool("LIVE_REQUIRE_APPROVED", True):
        return None
    try:
        status = _strategy_states()[strategy]["status"]
    except Exception as exc:
        return f"读不到策略状态，保守拒绝实盘：{type(exc).__name__}"
    if status != strategy_lab.CANDIDATE:
        return (f"策略 {strategy} 当前状态 {status}，不是已批准的实盘候选；实盘只接受通过晋级门槛并经人工批准的策略"
                "（看板“策略竞争”面板）。")
    return None


def _set_halt(halted: bool) -> None:
    global _ENTRIES_HALTED
    _ENTRIES_HALTED = halted
    _save_settings()
    try:
        _paper_init()
        now = _now_iso()
        with _paper_connect() as conn:
            if conn.execute("SELECT 1 FROM strategy_state WHERE strategy='__halt__'").fetchone():
                conn.execute("UPDATE strategy_state SET status=?,updated_at=? WHERE strategy='__halt__'",
                             ("HALTED" if halted else "RUNNING", now))
            else:
                conn.execute("INSERT INTO strategy_state(strategy,status,reason,updated_at) VALUES('__halt__',?,NULL,?)",
                             ("HALTED" if halted else "RUNNING", now))
            _paper_event(conn, None, "ENTRIES_HALTED" if halted else "ENTRIES_RESUMED", {})
            conn.commit()
    except Exception:
        pass


def _load_halt() -> None:
    """启动时以数据库为准（文件在 Render 免费实例上重启会丢）。"""
    global _ENTRIES_HALTED
    try:
        _paper_init()
        with _paper_connect() as conn:
            row = conn.execute("SELECT status FROM strategy_state WHERE strategy='__halt__'").fetchone()
        if row:
            _ENTRIES_HALTED = row["status"] == "HALTED"
    except Exception:
        pass


def _upsert_trade_mode_rows(conn, now: str) -> None:
    """把当前模式和上次非 paper 模式写进 strategy_state（__trade_mode__ /
    __trade_mode_prev__ 行）。调用方负责 commit。"""
    if conn.execute("SELECT 1 FROM strategy_state WHERE strategy='__trade_mode__'").fetchone():
        conn.execute("UPDATE strategy_state SET status=?,updated_at=? WHERE strategy='__trade_mode__'",
                     (_TRADE_MODE, now))
    else:
        conn.execute("INSERT INTO strategy_state(strategy,status,reason,updated_at) VALUES('__trade_mode__',?,NULL,?)",
                     (_TRADE_MODE, now))
    if _TRADE_MODE_PREV:
        if conn.execute("SELECT 1 FROM strategy_state WHERE strategy='__trade_mode_prev__'").fetchone():
            conn.execute("UPDATE strategy_state SET status=?,updated_at=? WHERE strategy='__trade_mode_prev__'",
                         (_TRADE_MODE_PREV, now))
        else:
            conn.execute("INSERT INTO strategy_state(strategy,status,reason,updated_at) VALUES('__trade_mode_prev__',?,NULL,?)",
                         (_TRADE_MODE_PREV, now))


def _set_trade_mode(mode: str) -> bool:
    """切交易模式并持久化（设置文件 + 数据库 __trade_mode__ 行），记一条
    TRADE_MODE_CHANGED 事件。切到非 paper 时记住它为上次模式；切到 paper
    时记住当前非 paper 模式，供 /live/switch 恢复用。halt 不动。
    返回设置文件是否写成功；数据库写失败不抛错（文件已写，重启会再同步）。"""
    global _TRADE_MODE, _TRADE_MODE_PREV, _LIVE_ENABLED
    if mode not in TRADE_MODES:
        raise ValueError(f"trade_mode 只能是 paper/demo/live，收到 {mode!r}")
    prev_mode = _TRADE_MODE
    if mode in ("demo", "live"):
        _TRADE_MODE_PREV = mode
    elif prev_mode in ("demo", "live"):
        _TRADE_MODE_PREV = prev_mode
    _TRADE_MODE = mode
    _LIVE_ENABLED = mode != "paper"
    persisted = _save_settings()
    try:
        _paper_init()
        with _paper_connect() as conn:
            _upsert_trade_mode_rows(conn, _now_iso())
            _paper_event(conn, None, "TRADE_MODE_CHANGED", {"mode": mode, "prev_mode": prev_mode})
            conn.commit()
    except Exception:
        pass
    return persisted


def _persist_ai_capital() -> None:
    """v2.0.0-p25：ai_capital 写进数据库 strategy_state（__ai_capital__ 行），
    部署/重启不再回退到环境变量。数据库写失败不抛错。"""
    try:
        _paper_init()
        with _paper_connect() as conn:
            if conn.execute("SELECT 1 FROM strategy_state WHERE strategy='__ai_capital__'").fetchone():
                conn.execute("UPDATE strategy_state SET status=?,updated_at=? WHERE strategy='__ai_capital__'",
                             (repr(_AI_CAPITAL_USDT), _now_iso()))
            else:
                conn.execute("INSERT INTO strategy_state(strategy,status,reason,updated_at) VALUES('__ai_capital__',?,NULL,?)",
                             (repr(_AI_CAPITAL_USDT), _now_iso()))
            conn.commit()
    except Exception:
        pass


def _load_ai_capital() -> None:
    """启动时加载 ai_capital：数据库 __ai_capital__ 行优先，其次设置文件/环境变量
    （模块加载时已读）。数据库无记录时把当前值写入，之后以数据库为准。"""
    global _AI_CAPITAL_USDT
    try:
        _paper_init()
        with _paper_connect() as conn:
            row = conn.execute("SELECT status FROM strategy_state WHERE strategy='__ai_capital__'").fetchone()
        if row:
            value = float(row["status"])
            if 0.01 <= value <= 100000:
                _AI_CAPITAL_USDT = value
                _save_settings()
                return
    except Exception:
        pass
    _persist_ai_capital()


def _load_trade_mode() -> None:
    """启动时加载交易模式：数据库 __trade_mode__ 行优先，其次设置文件，
    两者都没有时按 _LIVE_ENABLED + OKX_DEMO 迁移（只在首次启动用），
    默认 paper。迁移结果会持久化，之后改 OKX_DEMO 不再切换环境。"""
    global _TRADE_MODE, _TRADE_MODE_PREV, _LIVE_ENABLED
    db_mode = None
    db_prev = None
    try:
        _paper_init()
        with _paper_connect() as conn:
            row = conn.execute("SELECT status FROM strategy_state WHERE strategy='__trade_mode__'").fetchone()
            if row:
                db_mode = row["status"]
            prow = conn.execute("SELECT status FROM strategy_state WHERE strategy='__trade_mode_prev__'").fetchone()
            if prow:
                db_prev = prow["status"]
    except Exception:
        pass
    if db_mode in TRADE_MODES:
        _TRADE_MODE = db_mode
    else:
        try:
            saved = json.loads(AI_SETTINGS_PATH.read_text(encoding="utf-8"))
            if isinstance(saved.get("trade_mode"), str) and saved["trade_mode"] in TRADE_MODES:
                _TRADE_MODE = saved["trade_mode"]
            elif _LIVE_ENABLED:
                _TRADE_MODE = "demo" if _env_bool("OKX_DEMO", False) else "live"
            else:
                _TRADE_MODE = "paper"
        except (OSError, ValueError):
            if _LIVE_ENABLED:
                _TRADE_MODE = "demo" if _env_bool("OKX_DEMO", False) else "live"
            else:
                _TRADE_MODE = "paper"
    if db_prev in ("demo", "live"):
        _TRADE_MODE_PREV = db_prev
    elif _TRADE_MODE in ("demo", "live"):
        _TRADE_MODE_PREV = _TRADE_MODE
    _LIVE_ENABLED = _TRADE_MODE != "paper"
    _save_settings()
    try:
        _paper_init()
        with _paper_connect() as conn:
            _upsert_trade_mode_rows(conn, _now_iso())
            conn.commit()
    except Exception:
        pass


# ---------------------------------------------------------------- 策略竞争：只开模拟仓
def _lab_open(sig: dict[str, Any], price: Optional[float]) -> dict[str, Any]:
    name, sym, side = sig["strategy"], sig["symbol"], sig["side"]
    signal_id = f"lab-{name}-{sym}-{sig['bar']}"
    if not price or not math.isfinite(price) or price <= 0:
        return {"opened": False, "reason": "没有最新成交价"}
    with _PAPER_LOCK:
        preview = _risk_v2_preview(sym, side, price, None,
                                   {"score": strategies.NEUTRAL_SCORE, "indicators": {"atr": sig["atr"]}})
        if not preview.get("ok"):
            _log_risk_reject(signal_id, sym, side, preview.get("reason"))
            return {"opened": False, "reason": preview.get("reason")}
        record = {"signal_id": signal_id, "symbol": sym, "direction": side, "source": "strategy-lab",
                  "strategy": name, "strategy_reason": sig["reason"], "liq_24h": sig.get("liq"),
                  "entry": preview["entry"], "stop": preview["stop"], "tp1": preview["tp1"], "tp2": preview["tp2"],
                  "reward_risk": preview["reward_risk"], "risk_usdt": preview["risk_usdt"],
                  "nominal_usdt": preview["nominal_usdt"], "notional_usdt": preview["notional_usdt"],
                  "quantity": preview["quantity"], "leverage": preview["leverage"],
                  "signal_score": strategies.NEUTRAL_SCORE, "received_at_utc": _now_iso()}
        res = _paper_open_from_webhook(record, preview)
    return {"opened": bool(res.get("opened")), "reason": res.get("reason"), "signal_id": signal_id}


def _strategy_scan_limit() -> int:
    """实验室每轮扫描币数（按成交额降序取前 N 个）。p17 默认 49；p18 起流动性门槛按模式分档
    （模拟盘 500 万），币池变大，默认放宽到 120，仍是每小时一轮、K 线有 45 秒缓存。
    环境变量 STRATEGY_SCAN_SYMBOLS 可覆盖；非法值回退到默认 120。"""
    try:
        return max(1, int(os.environ.get("STRATEGY_SCAN_SYMBOLS", "120")))
    except ValueError:
        return 120


market_router.MODE_PROVIDER = lambda: _TRADE_MODE  # p18：流动性门槛按交易模式分档（见 market_router.liquidity_min）


def _lab_scan_once(bar: int) -> dict[str, Any]:
    out: dict[str, Any] = {"bar": bar, "symbols": 0, "signals": 0, "opened": [], "rejected": [], "skipped": None}
    blocked = _entries_blocked()
    if blocked:
        out["skipped"] = blocked
        out["transient"] = not _ENTRIES_HALTED  # 手动停开仓不重试；数据库/行情异常可能很快恢复，值得重试
        return out
    if not risk_engine.enabled():
        out["skipped"] = "RISK_V2 已关闭，策略竞争不开仓"
        return out
    states = _strategy_states()
    active = [n for n in strategy_lab.LAB if states[n]["status"] != strategy_lab.PAUSED]
    if not active:
        out["skipped"] = "四个策略都已暂停"
        return out
    limit = _strategy_scan_limit()
    universe = market_router.get_liquid_universe()[:limit]
    tickers = market_router.get_tickers()
    found: list[dict[str, Any]] = []
    for u in universe:
        sym = u["symbol"]
        try:
            h1, h4 = market_router.cached_candles(sym, "1h", 100), market_router.cached_candles(sym, "4h", 100)
        except Exception as exc:
            out["rejected"].append({"symbol": sym, "reason": f"行情不可用：{exc}"})
            continue
        out["symbols"] += 1
        for sig in strategies.evaluate(h1, h4, active):
            found.append({**sig, "symbol": sym, "bar": h1[-1]["time"], "liq": u.get("notional_24h_usdt")})
    out["signals"] = len(found)
    # 行情大面积取不到时这一轮等于白扫，标成可重试（避免整整一小时没机会）
    out["transient"] = bool(universe) and len(out["rejected"]) > len(universe) * 0.3
    counts = {n: len(v) for n, v in _strategy_trades().items()}
    for sig in strategy_lab.priority(counts, found):
        res = _lab_open(sig, _f((tickers.get(sig["symbol"]) or {}).get("last")))
        item = {"strategy": sig["strategy"], "symbol": sig["symbol"], "side": sig["side"], "reason": res.get("reason")}
        (out["opened"] if res["opened"] else out["rejected"]).append(item)
    return out


LAB_RETRY_EVERY, LAB_RETRY_MAX, LAB_RETRY_WINDOW = 120, 5, 900  # 秒：间隔 / 最多几次 / 整点后多久内还算有效


def _lab_should_scan(now: float) -> bool:
    """每根 1h K 线收盘后 90 秒扫一次（保证拿到的都是已收盘数据）。p18：这一轮因数据库/行情异常
    被跳过（或行情大面积取不到）时，在整点后 15 分钟内每 2 分钟重试，最多 5 次，不再白等一小时。"""
    bar = int(now // 3600)
    into = now - bar * 3600
    if into < 90:
        return False
    if _LAB["last_bar"] != bar:
        return True
    return bool(_LAB.get("needs_retry")) and _LAB.get("retries", 0) < LAB_RETRY_MAX \
        and into <= LAB_RETRY_WINDOW and now - _LAB.get("last_try", 0.0) >= LAB_RETRY_EVERY


def _log_lab_scan(res: dict[str, Any]) -> None:
    """每轮扫描留一条摘要（paper_events.LAB_SCAN），开单漏斗按它统计；写失败不影响扫描。"""
    try:
        reasons: dict[str, int] = {}
        for r in res.get("rejected", []):
            key = str(r.get("reason") or "")[:60]
            reasons[key] = reasons.get(key, 0) + 1
        _paper_init()
        with _paper_connect() as conn:
            _paper_event(conn, None, "LAB_SCAN", {
                "bar": res.get("bar"), "symbols": res.get("symbols", 0), "signals": res.get("signals", 0),
                "opened": len(res.get("opened", [])), "skipped": res.get("skipped"),
                "rejected_reasons": reasons})
            conn.commit()
    except Exception:
        pass


def _lab_loop() -> None:
    _LAB["running"] = True
    last_pause = 0.0
    while True:
        try:
            now = time.time()
            bar = int(now // 3600)
            if _env_bool("STRATEGY_LAB", True) and _lab_should_scan(now):
                retry = _LAB["last_bar"] == bar
                _LAB.update(retries=(_LAB.get("retries", 0) + 1) if retry else 0, last_try=now)
                _LAB["last_bar"] = bar  # 先标记，避免行情持续异常时每 30 秒重试
                res = _lab_scan_once(bar)
                _LAB["needs_retry"] = bool(res.get("transient"))
                _LAB.update(last_result=res, last_scan=_now_iso(), last_error=None)
                _log_lab_scan(res)
            if now - last_pause >= 300:
                last_pause = now
                for c in _strategy_autopause():
                    _LAB["last_result"] = {**(_LAB["last_result"] or {}), "paused": c}
        except Exception as exc:
            _LAB["last_error"] = f"{type(exc).__name__}: {exc}"
            _LAB["needs_retry"] = True  # 扫描本身抛异常也算可重试
        time.sleep(30)


@app.on_event("startup")
def _start_strategy_lab() -> None:
    _load_halt()
    _load_trade_mode()
    if not _LAB["running"]:
        threading.Thread(target=_lab_loop, name="strategy-lab", daemon=True).start()


@app.get("/funnel")
def funnel_status(hours: float = 6.0) -> dict[str, Any]:
    """p18：开单漏斗（只读）。最近 N 小时工作台信号和实验室扫描各被哪一道关卡挡掉多少。"""
    try:
        hours = min(72.0, max(1.0, float(hours)))
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        _paper_init()
        with _paper_connect() as conn:
            ev = conn.execute("""SELECT event, detail_json FROM paper_events WHERE created_at >= ? AND event IN
                ('SIGNAL_VALIDATION_REJECTED','SIGNAL_GATE_REJECTED','RISK_REJECTED','LAB_SCAN')
                ORDER BY id DESC LIMIT 3000""", (since,)).fetchall()
            st = conn.execute("SELECT status, COUNT(*) AS n FROM paper_signals WHERE created_at >= ? GROUP BY status",
                              (since,)).fetchall()
        events = []
        for r in ev:
            try:
                events.append({"event": r["event"], "detail": json.loads(r["detail_json"] or "{}")})
            except (ValueError, TypeError):
                continue
        out = funnel.build(hours, events, {r["status"]: int(r["n"]) for r in st},
                           {"current_min": market_router.liquidity_min(), "live_min": market_router.liquidity_live_min()})
        return {"ok": True, "trade_mode": _TRADE_MODE, "lab_last_scan": _LAB.get("last_scan"), **out}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


@app.get("/strategies")
def strategies_status() -> dict[str, Any]:
    """阶段 5/6：策略竞争榜（只读）：状态、成交统计、晋级门槛逐项结果。"""
    try:
        return _strategies_report()
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _strategy_backtest_job(symbols: list[str], days: int, capital: float) -> None:
    try:
        report = strategy_backtest.run_live(symbols, days, capital,
                                            progress=lambda m: _BACKTEST.update(progress=m))
        if not report.get("ok"):
            _BACKTEST["error"] = report.get("reason")
            return
        _LAB["backtest_report"] = report
        _paper_init()
        with _paper_connect() as conn:
            _paper_event(conn, None, "STRATEGY_BACKTEST_REPORT", report)
            conn.commit()
    except Exception as exc:
        _BACKTEST["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        _BACKTEST.update(running=False, progress=None)


@app.post("/strategies/backtest")
def strategies_backtest(payload: dict = Body(default={}), x_admin_token: Optional[str] = Header(default=None)):
    """后台跑四个策略的历史回测 + 样本外验证（需管理令牌；与其它回测共用“同时只跑一个”的限制）。"""
    denied = _admin_denied(x_admin_token)
    if denied:
        return denied
    try:
        raw = (payload or {}).get("symbols") or backtest_v2.DEFAULT_SYMBOLS
        if not isinstance(raw, list):
            raise ValueError
        symbols = list(dict.fromkeys(market_router.normalize_symbol(x) for x in raw))
        days = int((payload or {}).get("days") or 180)
    except (TypeError, ValueError):
        return JSONResponse(status_code=400, content={"ok": False, "reason": "symbols 须为数组，days 须为整数"})
    if not 1 <= len(symbols) <= 5 or not 60 <= days <= 365:
        return JSONResponse(status_code=400, content={"ok": False, "reason": "最多 5 个币，天数 60~365（512MB 实例限制）"})
    with _BACKTEST_LOCK:
        if _BACKTEST["running"]:
            return JSONResponse(status_code=409, content={"ok": False, "reason": "已有回测在运行"})
        _BACKTEST.update(running=True, progress="排队", error=None)
    threading.Thread(target=_strategy_backtest_job, args=(symbols, days, _AI_CAPITAL_USDT),
                     name="strategy-backtest", daemon=True).start()
    return {"ok": True, "started": True, "symbols": symbols, "days": days}


@app.post("/strategies/action")
def strategies_action(payload: dict = Body(...), x_admin_token: Optional[str] = Header(default=None)):
    """人工操作：approve（晋级为实盘候选）/ pause / resume（恢复被暂停的）/ revoke（候选降回模拟）。"""
    denied = _admin_denied(x_admin_token)
    if denied:
        return denied
    name, action = (payload or {}).get("strategy"), (payload or {}).get("action")
    note = str((payload or {}).get("note") or "")[:200]
    if name not in strategy_lab.ALL or action not in ("approve", "pause", "resume", "revoke"):
        return JSONResponse(status_code=400, content={"ok": False, "reason": "strategy 或 action 不合法"})
    row = next(r for r in _strategies_report()["strategies"] if r["strategy"] == name)
    status = row["status"]
    if action == "approve":
        if status == strategy_lab.CANDIDATE:
            return {"ok": True, "status": status, "reason": "已经是实盘候选"}
        if not row["promotion"]["eligible"]:
            failed = [c["name"] for c in row["promotion"]["checks"] if not c["ok"]]
            return JSONResponse(status_code=409, content={"ok": False, "reason": "未满足晋级门槛：" + "；".join(failed),
                                                          "promotion": row["promotion"]})
        _set_strategy_state(name, strategy_lab.CANDIDATE, "人工批准晋级为实盘候选", note, event="STRATEGY_APPROVED")
    elif action == "pause":
        _set_strategy_state(name, strategy_lab.PAUSED, "人工暂停", note, event="STRATEGY_PAUSED")
    elif action == "resume":
        if status != strategy_lab.PAUSED:
            return JSONResponse(status_code=409, content={"ok": False, "reason": f"当前状态是 {status}，不是暂停"})
        _set_strategy_state(name, strategy_lab.ACTIVE, "人工恢复（自动淘汰规则只看恢复之后的新交易）", note, event="STRATEGY_RESUMED")
    else:
        if status != strategy_lab.CANDIDATE:
            return JSONResponse(status_code=409, content={"ok": False, "reason": f"当前状态是 {status}，不是候选"})
        _set_strategy_state(name, strategy_lab.ACTIVE, "人工撤销候选资格", note, event="STRATEGY_REVOKED")
    return {"ok": True, "status": _strategy_states()[name]["status"]}


# ---------------------------------------------------------------- 实盘安全：停开仓 / 紧急平仓
@app.get("/safety")
def safety_status() -> dict[str, Any]:
    return {"ok": True, "entries_halted": _ENTRIES_HALTED, "entries_blocked_reason": _entries_blocked(),
            "live": _live_trading_status(), "live_require_approved": _env_bool("LIVE_REQUIRE_APPROVED", True),
            "checked_at": _now_iso()}


@app.post("/halt")
def halt(payload: dict = Body(...), x_admin_token: Optional[str] = Header(default=None)):
    """一键停止 / 恢复新开仓（工作台信号、策略竞争、实盘全部生效）。已有持仓照常管理。"""
    denied = _admin_denied(x_admin_token)
    if denied:
        return denied
    halted = (payload or {}).get("halted")
    if not isinstance(halted, bool):
        return JSONResponse(status_code=400, content={"ok": False, "reason": "halted 必须是 true/false"})
    _set_halt(halted)
    return {"ok": True, "entries_halted": _ENTRIES_HALTED}


def _emergency_close_paper() -> list[dict[str, Any]]:
    closed = []
    with _PAPER_LOCK:
        _paper_init()
        try:
            tickers = market_router.get_tickers(force=True)
        except Exception:
            tickers = {}
        with _paper_connect() as conn:
            for pos in conn.execute("SELECT * FROM paper_positions WHERE status='OPEN'").fetchall():
                live_px = _f((tickers.get(pos["symbol"]) or {}).get("last"))
                price = live_px or _f(pos["last_price"]) or float(pos["entry"])
                pnl = _paper_close_piece(conn, pos, float(pos["remaining_qty"]), price, "EMERGENCY_CLOSE")
                conn.execute("UPDATE paper_positions SET status='CLOSED',closed_at=? WHERE id=?", (_now_iso(), pos["id"]))
                closed.append({"symbol": pos["symbol"], "side": pos["side"], "exit": price,
                               "price_source": "ticker" if live_px else "last_price", "net_pnl": round(pnl, 6)})
            conn.commit()
    return closed


def _emergency_close_live() -> dict[str, Any]:
    """平掉 OKX 账户全部永续持仓并撤掉未触发的 OCO 保护单。只平仓，不开仓。
    注意：这段没有对真实 OKX 联调过，只做了离线单测；第一次请先在看板切到模拟盘模式试。"""
    if not all(_okx_creds()):
        return {"attempted": False, "reason": "未配置 OKX 凭据，没有操作实盘"}
    out: dict[str, Any] = {"attempted": True, "closed": [], "errors": [], "algos_cancelled": 0, "remaining": None}
    with _LIVE_LOCK:
        pos = _okx_call("GET", "/api/v5/account/positions", {"instType": "SWAP"})
        if pos.get("code") != "0":
            out["errors"].append("读取持仓失败：" + _okx_err(pos))
            return out
        for x in pos.get("data", []):
            try:
                if abs(float(x.get("pos") or 0)) <= 0:
                    continue
            except (TypeError, ValueError):
                continue
            body = {"instId": x["instId"], "mgnMode": x.get("mgnMode") or "isolated", "autoCxl": True}
            if x.get("posSide") in ("long", "short"):
                body["posSide"] = x["posSide"]
            r = _okx_call("POST", "/api/v5/trade/close-position", body=body)
            (out["closed"] if r.get("code") == "0" else out["errors"]).append(
                x["instId"] if r.get("code") == "0" else f"{x['instId']}: {_okx_err(r)}")
        al = _okx_call("GET", "/api/v5/trade/orders-algo-pending", {"ordType": "oco", "instType": "SWAP"})
        if al.get("code") == "0":
            items = [{"algoId": a["algoId"], "instId": a["instId"]} for a in al.get("data", []) if a.get("algoId")]
            for i in range(0, len(items), 10):
                r = _okx_call("POST", "/api/v5/trade/cancel-algos", body=items[i:i + 10])
                if r.get("code") == "0":
                    out["algos_cancelled"] += len(items[i:i + 10])
                else:
                    out["errors"].append("撤保护单失败：" + _okx_err(r))
        chk = _okx_call("GET", "/api/v5/account/positions", {"instType": "SWAP"})
        if chk.get("code") == "0":
            out["remaining"] = [x.get("instId") for x in chk.get("data", []) if abs(float(x.get("pos") or 0)) > 0]
    return out


@app.post("/emergency/close")
def emergency_close(payload: dict = Body(...), x_admin_token: Optional[str] = Header(default=None)):
    """紧急平仓：先停止新开仓，再平模拟仓；scope=all 时同时平 OKX 实盘仓位并撤保护单。
    需要管理令牌 + confirm=true。不看 LIVE_TRADING / DRY_RUN（关掉实盘之后仍然要能平掉遗留仓位）。"""
    denied = _admin_denied(x_admin_token)
    if denied:
        return denied
    if (payload or {}).get("confirm") is not True or (payload or {}).get("scope") not in ("paper", "all"):
        return JSONResponse(status_code=400, content={"ok": False,
                            "reason": "需要 confirm=true，且 scope 为 paper（只平模拟仓）或 all（模拟 + OKX 实盘）"})
    _set_halt(True)
    res: dict[str, Any] = {"ok": True, "entries_halted": True, "paper_closed": _emergency_close_paper()}
    if payload["scope"] == "all":
        try:
            res["live"] = _emergency_close_live()
        except Exception as exc:
            res["live"] = {"attempted": True, "errors": [f"{type(exc).__name__}: {exc}。请立刻到 OKX 手动核对持仓。"]}
        if res["live"].get("errors") or res["live"].get("remaining"):
            res["ok"] = False
    return res


@app.get("/signals/v2")
def signals_v2(refresh: bool = False) -> dict[str, Any]:
    """v2.0 阶段 1：流动性币池多指标评分扫描（只读，结果缓存 SCAN_CACHE_SECONDS 秒）。"""
    try:
        return signal_scanner.scan(force=refresh)
    except Exception as exc:
        return {"ok": False, "engine": "v2.0-phase1", "error": f"{type(exc).__name__}: {exc}"}


@app.get("/signals/score")
def signals_score(symbol: str = "BTCUSDT") -> dict[str, Any]:
    """单币评分明细（含各维度得分与拦截原因）。"""
    try:
        ok, why, liq = market_router.liquidity_ok(symbol)
        return {"liquidity_ok": ok, "liquidity_reason": why, "liquidity": liq,
                "score": signal_scanner.score_live(symbol)}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------- 实盘持仓只读快照（v2.0.0-p16）
_LIVE_POSITIONS_CACHE_TTL_SECONDS = 30
_LIVE_POSITIONS_CACHE: dict[str, Any] = {"at": 0.0, "data": None, "mode": None}
_LIVE_POSITIONS_CACHE_LOCK = threading.Lock()


def _okx_pos_side(row: dict[str, Any]) -> str:
    """OKX 持仓行转 LONG/SHORT：long_short 模式看 posSide，net 模式看 pos 正负。"""
    ps = str(row.get("posSide") or "").lower()
    if ps == "long":
        return "LONG"
    if ps == "short":
        return "SHORT"
    try:
        return "LONG" if float(row.get("pos") or 0) > 0 else "SHORT"
    except (TypeError, ValueError):
        return "LONG"


def _live_positions_snapshot() -> dict[str, Any]:
    """实盘持仓只读快照：数据库 live_positions OPEN 行 + OKX 持仓对账。

    只读，不下单、不改仓、不撤单。paper 模式读实盘账户（p15 定好的只读默认
    身份），demo 模式读模拟盘。OKX 读失败时返回数据库记录并标 okx_unavailable；
    只有 OKX 读成功、数据库行在 OKX 上找不到时才标 stale（OKX 读失败时不
    能断定仓已平，stale 保持 False）。数据库行从不删除。
    """
    _paper_init()
    mode = _TRADE_MODE
    reading = "demo" if mode == "demo" else "live"

    def _f(v: Any) -> Optional[float]:
        try:
            return float(v) if v is not None and v != "" else None
        except (TypeError, ValueError):
            return None

    with _paper_connect() as conn:
        db_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM live_positions WHERE status='OPEN' ORDER BY id DESC").fetchall()]
    db_by_key = {(r.get("inst_id"), r.get("side")): r for r in db_rows}
    positions: list[dict[str, Any]] = []
    unknown_count = 0
    stale_count = 0
    okx_unavailable = False
    reason: Optional[str] = None
    okx_rows: list[dict[str, Any]] = []
    if not all(_okx_creds()):
        okx_unavailable = True
        reason = "OKX 密钥未配置，无法读取 OKX 持仓"
    else:
        try:
            resp = _okx_call("GET", "/api/v5/account/positions", {"instType": "SWAP"})
        except Exception as exc:
            resp = None
            okx_unavailable = True
            reason = f"读取 OKX 持仓异常：{type(exc).__name__}"
        if resp is not None:
            if resp.get("code") != "0":
                okx_unavailable = True
                reason = "读取 OKX 持仓失败：" + _okx_err(resp)
            else:
                for x in resp.get("data") or []:
                    try:
                        if abs(float(x.get("pos") or 0)) > 0:
                            okx_rows.append(x)
                    except (TypeError, ValueError):
                        continue
    matched_keys: set[tuple[str, str]] = set()
    for x in okx_rows:
        inst = str(x.get("instId") or "")
        side = _okx_pos_side(x)
        symbol = market_router.normalize_symbol(inst)
        rec = db_by_key.get((inst, side))
        try:
            qty = abs(float(x.get("pos") or 0))
        except (TypeError, ValueError):
            qty = 0.0
        if rec is not None:
            matched_keys.add((inst, side))
            positions.append({
                "symbol": rec.get("symbol") or symbol, "inst_id": inst, "side": side,
                "entry": _f(rec.get("entry")),
                "last_price": _f(x.get("last")) if _f(x.get("last")) is not None else _f(rec.get("last_price")),
                "unrealized_pnl_usdt": _f(x.get("upl")),
                "quantity": _f(rec.get("quantity")), "remaining_qty": _f(rec.get("remaining_qty")),
                "leverage": _f(x.get("lever")), "margin_usdt": _f(x.get("margin")),
                "liq_price": _f(x.get("liqPx")),
                "stop": _f(rec.get("stop")), "tp1": _f(rec.get("tp1")), "tp2": _f(rec.get("tp2")),
                "ladder_level": _f(rec.get("ladder_level")), "opened_at": rec.get("opened_at"),
                "unknown": False, "stale": False,
            })
        else:
            unknown_count += 1
            opened = None
            try:
                ct = int(x.get("cTime") or 0)
                if ct:
                    opened = datetime.fromtimestamp(ct / 1000, timezone.utc).isoformat()
            except (TypeError, ValueError):
                opened = None
            positions.append({
                "symbol": symbol, "inst_id": inst, "side": side,
                "entry": _f(x.get("avgPx")), "last_price": _f(x.get("last")),
                "unrealized_pnl_usdt": _f(x.get("upl")),
                "quantity": qty, "remaining_qty": qty,
                "leverage": _f(x.get("lever")), "margin_usdt": _f(x.get("margin")),
                "liq_price": _f(x.get("liqPx")),
                "stop": None, "tp1": None, "tp2": None,
                "ladder_level": None, "opened_at": opened,
                "unknown": True, "stale": False,
            })
    for r in db_rows:
        key = (r.get("inst_id"), r.get("side"))
        if key in matched_keys:
            continue
        stale = not okx_unavailable
        if stale:
            stale_count += 1
        positions.append({
            "symbol": r.get("symbol"), "inst_id": r.get("inst_id"), "side": r.get("side"),
            "entry": _f(r.get("entry")),
            "last_price": _f(r.get("last_price")) if _f(r.get("last_price")) is not None else _f(r.get("best_price")),
            "unrealized_pnl_usdt": None,
            "quantity": _f(r.get("quantity")), "remaining_qty": _f(r.get("remaining_qty")),
            "leverage": None, "margin_usdt": None, "liq_price": None,
            "stop": _f(r.get("stop")), "tp1": _f(r.get("tp1")), "tp2": _f(r.get("tp2")),
            "ladder_level": _f(r.get("ladder_level")), "opened_at": r.get("opened_at"),
            "unknown": False, "stale": stale,
        })
    out: dict[str, Any] = {"ok": True, "trade_mode": mode, "okx_key_set": _okx_key_set(),
                           "reading_account": reading, "positions": positions,
                           "unknown_count": unknown_count, "stale_count": stale_count,
                           "okx_unavailable": okx_unavailable,
                           "cached": False, "cache_age_seconds": 0.0,
                           "checked_at": _now_iso()}
    if reason is not None:
        out["reason"] = reason
    return out


@app.get("/paper")
def paper() -> dict[str, Any]:
    """v1.8.0 persistent SQLite paper ledger. v2.0.0-p8：60 秒快照缓存。"""
    now = time.time()
    with _PAPER_CACHE_LOCK:
        data = _PAPER_CACHE["data"]
        if data is not None and now - _PAPER_CACHE["at"] < PAPER_CACHE_TTL_SECONDS:
            out = dict(data)
            out["cached"] = True
            out["cache_age_seconds"] = round(now - _PAPER_CACHE["at"], 1)
            return out
    try:
        snap = _paper_snapshot()
        snap["db_persistent"] = _db_persistent()
        snap["cached"] = False
        snap["cache_age_seconds"] = 0.0
    except Exception as exc:
        return {"exists": False, "has_position": False, "mode": "paper",
                "error": str(exc), "note": "模拟账本读取失败，请检查 Persistent Disk"}
    with _PAPER_CACHE_LOCK:
        _PAPER_CACHE.update(at=time.time(), data=snap)
    return snap


@app.get("/live/positions")
def live_positions() -> dict[str, Any]:
    """v2.0.0-p16：实盘持仓只读快照（数据库 live_positions OPEN 行 + OKX 持仓对账）。
    只读接口，不需要管理令牌，跟 /paper、/health 一样供看板拉取。30 秒缓存
    只缓存 OKX 读成功的那次结果（失败不缓存；模式切换后缓存失效）。"""
    now = time.time()
    with _LIVE_POSITIONS_CACHE_LOCK:
        data = _LIVE_POSITIONS_CACHE["data"]
        if (data is not None and _LIVE_POSITIONS_CACHE.get("mode") == _TRADE_MODE
                and now - _LIVE_POSITIONS_CACHE["at"] < _LIVE_POSITIONS_CACHE_TTL_SECONDS):
            out = dict(data)
            out["cached"] = True
            out["cache_age_seconds"] = round(now - _LIVE_POSITIONS_CACHE["at"], 1)
            return out
    try:
        snap = _live_positions_snapshot()
    except Exception as exc:
        return {"ok": False, "trade_mode": _TRADE_MODE, "okx_key_set": _okx_key_set(),
                "reading_account": "demo" if _TRADE_MODE == "demo" else "live",
                "positions": [], "unknown_count": 0, "stale_count": 0,
                "okx_unavailable": True,
                "reason": f"读取实盘持仓失败：{type(exc).__name__}: {exc}",
                "cached": False, "cache_age_seconds": 0.0, "checked_at": _now_iso()}
    if not snap.get("okx_unavailable"):
        with _LIVE_POSITIONS_CACHE_LOCK:
            _LIVE_POSITIONS_CACHE.update(at=time.time(), data=snap, mode=_TRADE_MODE)
    return snap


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


def _validate_webhook_signal(payload: dict[str, Any], trend: dict[str, Any],
                             risk_v2: bool = False, paper: bool = False) -> dict[str, Any]:
    """校验一条 webhook 信号，算出止损/止盈和仓位预览。

    返回 ok=True 时带 order_payload（可直接喂给 _build_order_preview /
    execute_live_order）；ok=False 时带 reason，说明哪条守卫拦住了。
    守卫顺序：字段与方向 → 时间戳新鲜度 → 趋势配合/同向 → 价格贴近市价
    → 摆动止损/止盈与 RR → 仓位与杠杆（复用 _build_order_preview 的校验）。
    paper=True 时（模拟盘走 v1 摆动止损路径，RISK_V2 关闭时）：杠杆上限
    不拒绝，v2.0.0-p7 起模拟盘不设杠杆上限；实盘一律按 20x 上限拒绝。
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
                          "达到持仓上限，不开新单"}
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
    if risk_v2:  # 价位和仓位在评分之后由阶段 2 计算
        return {"ok": True, "preview": {"side": direction}, "entry": entry}
    swing = _swing_levels(symbol, direction, entry)
    if not swing.get("ok"):
        return {"ok": False, "reason": swing.get("reason")}
    order_payload = {
        "symbol": symbol, "side": direction, "entry": entry,
        "stop": swing["stop"], "tp1": swing["tp1"], "tp2": swing["tp2"],
        "equity_usdt": _f(payload.get("equity_usdt"), _AI_CAPITAL_USDT),
    }
    preview = _build_order_preview(order_payload, enforce_leverage_cap=not paper)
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
    名义价值 < 5 USDT 不开。实盘另有：杠杆 > 20x 不开、最多同时 5 个
    实盘仓且同币不重复；模拟盘 v2.0.0-p7 起不限制同时持仓数和杠杆，
    高分信号按目标杠杆（>=80 分 20x、70~80 分 10x）直接定仓。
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
    # 阶段 6：手动停止 / 数据库或行情异常时不开新仓。放在登记去重之前，恢复后同一信号可重推
    blocked = _entries_blocked()
    if blocked:
        return {"accepted": False, "status_code": 200, "symbol": symbol, "signal_id": signal_id,
                "direction": str(payload.get("direction") or "").upper(), "gate": "halt", "reason": blocked}
    # 先完成行情校验，再登记去重。若行情接口临时异常导致请求 5xx，
    # 本地发送器可以安全重试，不会被“提前记为已收到”永久吞掉。
    trend = fetch_trend([symbol, "BTCUSDT"])
    # 阶段 2 只作用于模拟盘；实盘开启时价位与仓位仍走原逻辑
    risk_v2 = risk_engine.enabled() and not _live_trading_status()["live_trading"]
    check = _validate_webhook_signal({**payload, "symbol": symbol}, trend, risk_v2,
                                     paper=not _live_trading_status()["live_trading"])
    _WEBHOOK_SEEN_IDS[signal_id] = now
    # 清掉 1 小时以上的去重记录，避免内存一直涨。
    for old_id in [k for k, v in _WEBHOOK_SEEN_IDS.items()
                   if now - v >= WEBHOOK_DEDUP_SECONDS]:
        _WEBHOOK_SEEN_IDS.pop(old_id, None)
    if not check.get("ok"):
        _log_validation_reject(signal_id, symbol, str(payload.get("direction") or "").upper(), check.get("reason"))
        return {"accepted": False, "status_code": 200, "symbol": symbol,
                "signal_id": signal_id, "direction": str(payload.get("direction") or "").upper(),
                "reason": check.get("reason"),
                "btc_cooperates": trend.get("btc_cooperates")}
    v2_gate = None
    if _env_bool("SIGNAL_V2_GATE", True):
        v2_gate = signal_scanner.webhook_gate(symbol, str(check["preview"]["side"]))
        if not v2_gate.get("ok"):
            _log_gate_reject(signal_id, symbol, str(check["preview"]["side"]), v2_gate)
            return {"accepted": False, "status_code": 200, "symbol": symbol, "signal_id": signal_id,
                    "direction": str(payload.get("direction") or "").upper(),
                    "reason": v2_gate.get("reason"), "gate": "v2",
                    "signal_score": (v2_gate.get("score") or {}).get("score"),
                    "btc_cooperates": trend.get("btc_cooperates")}
    def _make_record(preview: dict[str, Any], fee_estimate: Optional[dict[str, Any]]) -> dict[str, Any]:
        record = {
            "signal_id": signal_id, "symbol": symbol, "strategy": strategy_lab.LEGACY,
            "direction": preview["side"], "source": "trend-workbench",
            "entry": preview["entry"], "stop": preview["stop"],
            "tp1": preview["tp1"], "tp2": preview["tp2"],
            "reward_risk": preview["reward_risk"],
            "risk_usdt": preview["risk_usdt"],
            "nominal_usdt": preview["nominal_usdt"],
            "notional_usdt": preview["notional_usdt"],
            "quantity": preview["quantity"],
            "leverage": preview["leverage"],
            "fee_estimate_usdt": (fee_estimate or {}).get("round_trip_fee_estimate_usdt"),
            "fee_estimate": fee_estimate,
            "btc_cooperates": trend.get("btc_cooperates"),
            "liq_24h": ((v2_gate or {}).get("liquidity") or {}).get("notional_24h_usdt"),
            "signal_score": ((v2_gate or {}).get("score") or {}).get("score"),
            "score_components": ((v2_gate or {}).get("score") or {}).get("components"),
            "score_indicators": ((v2_gate or {}).get("score") or {}).get("indicators"),
            "received_at_utc": _now_iso(),
        }
        return record

    live = _live_trading_status()
    if risk_v2 and live["live_trading"]:
        return {"accepted": False, "status_code": 200, "symbol": symbol, "signal_id": signal_id,
                "reason": "处理过程中实盘开关发生变化，本条信号作废"}
    if not live["live_trading"]:
        with _PAPER_LOCK:
            if risk_v2:
                preview = _risk_v2_preview(symbol, check["preview"]["side"], check["entry"],
                                           _f(payload.get("equity_usdt")), (v2_gate or {}).get("score"))
                if not preview.get("ok"):
                    _log_risk_reject(signal_id, symbol, check["preview"]["side"], preview.get("reason"))
                    return {"accepted": False, "status_code": 200, "symbol": symbol, "signal_id": signal_id,
                            "direction": check["preview"]["side"], "gate": "risk",
                            "reason": preview.get("reason"), "btc_cooperates": trend.get("btc_cooperates")}
                fee_estimate = _fee_estimate_for_notional(symbol, preview["notional_usdt"])
            else:
                preview, fee_estimate = check["preview"], check.get("fee_estimate")
            record = _make_record(preview, fee_estimate)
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
    preview = check["preview"]
    record = _make_record(preview, check.get("fee_estimate"))
    promo = _live_promotion_problem(strategy_lab.LEGACY)
    if promo:
        return {"accepted": False, "status_code": 200, "symbol": symbol, "signal_id": signal_id,
                "direction": record["direction"], "gate": "promotion", "reason": promo}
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


def _switch_trade_mode(target: str) -> tuple[bool, dict[str, Any], int]:
    """验证并切换交易模式（供 POST /trade/mode 与 POST /live/switch 共用）。

    切到 demo/live 时：先查目标那套密钥是否齐全，再在 _LIVE_LOCK 内临时切到
    目标模式读一次 OKX 账户配置并做权限检查（临时切换期间 _LIVE_LOCK 拦住
    所有 OKX 写操作，不会误下单）；失败就恢复原模式。切到 paper 永远允许。
    返回 (ok, body, http_status)。"""
    global _TRADE_MODE, _LIVE_ENABLED
    if target not in TRADE_MODES:
        return False, {"ok": False, "reason": "mode 只能是 paper/demo/live"}, 400
    if target == "paper":
        persisted = _set_trade_mode("paper")
        return True, {"ok": True, "persisted": persisted, "trade_mode": "paper",
                      "live_enabled": False, "status": _live_trading_status()}, 200
    k, sec, pw = _okx_creds_for(target)
    if not (k and sec and pw):
        if target == "demo":
            why = "模拟盘密钥 OKX_DEMO_API_KEY/SECRET/PASSPHRASE 未齐全，请先在 Render 配齐"
        else:
            why = "实盘密钥 OKX_API_KEY/SECRET/PASSPHRASE 未齐全，请先在 Render 配齐"
        return False, {"ok": False, "reason": why}, 400
    old_mode = _TRADE_MODE
    with _LIVE_LOCK:
        _TRADE_MODE = target  # 临时切过去，让 _okx_call 用目标那套密钥读配置
        _LIVE_ENABLED = True
        try:
            cfg = _okx_call("GET", "/api/v5/account/config")
        except Exception as exc:
            _TRADE_MODE = old_mode
            _LIVE_ENABLED = old_mode != "paper"
            return False, {"ok": False, "reason": f"读取 OKX 账户配置失败：{type(exc).__name__}"}, 502
        if cfg.get("code") != "0" or not cfg.get("data"):
            _TRADE_MODE = old_mode
            _LIVE_ENABLED = old_mode != "paper"
            return False, {"ok": False, "reason": "读取 OKX 账户配置失败：" + _okx_err(cfg)}, 400
        problem = _okx_perm_problem(cfg["data"][0])
        if problem:
            _TRADE_MODE = old_mode
            _LIVE_ENABLED = old_mode != "paper"
            return False, {"ok": False, "reason": problem}, 400
        persisted = _set_trade_mode(target)
    return True, {"ok": True, "persisted": persisted, "trade_mode": target,
                  "live_enabled": True, "status": _live_trading_status()}, 200


@app.post("/trade/mode")
def set_trade_mode(payload: dict = Body(...), x_admin_token: Optional[str] = Header(default=None)):
    """三档交易模式切换：{"mode": "paper"|"demo"|"live"}。需要管理令牌。
    切到 demo/live 要对应那套密钥齐全 + OKX 账户配置与权限检查通过；
    切到 paper 永远允许。halt 不受影响。"""
    denied = _admin_denied(x_admin_token)
    if denied is not None:
        return denied
    mode = (payload or {}).get("mode")
    if not isinstance(mode, str) or mode not in TRADE_MODES:
        return JSONResponse(status_code=400, content={"ok": False, "reason": "mode 只能是 paper/demo/live"})
    ok, body, code = _switch_trade_mode(mode)
    if not ok:
        return JSONResponse(status_code=code, content=body)
    return body


@app.post("/live/switch")
def live_switch(payload: dict = Body(...), x_admin_token: Optional[str] = Header(default=None)):
    """实盘开关入口（兼容老接口）：{"enabled": true/false}。需要管理令牌。
    v2.0.0-p15 起开关只是三档模式的简写：enabled=false → 切到 paper（并记住
    当前非 paper 模式为上次模式）；enabled=true → 恢复上次非 paper 模式，
    没有上次模式时模拟盘密钥齐全就 demo，否则 live。检查按目标模式那套密钥做。"""
    denied = _admin_denied(x_admin_token)
    if denied is not None:
        return denied
    enabled = (payload or {}).get("enabled")
    if not isinstance(enabled, bool):
        return JSONResponse(status_code=400, content={"ok": False, "reason": "enabled 必须是 true/false"})
    if not enabled:
        target = "paper"
    else:
        target = _TRADE_MODE_PREV
        if target not in ("demo", "live"):
            target = "demo" if all(_okx_creds_for("demo")) else "live"
    ok, body, code = _switch_trade_mode(target)
    if not ok:
        return JSONResponse(status_code=code, content=body)
    return body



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
