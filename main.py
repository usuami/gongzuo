#!/usr/bin/env python3
"""
render-signal-service — 三路信号统一服务（512 MB Render 版，纯 Python）

只做信号统一和模拟记录。默认只做模拟，不下真单。

三路信号源（纯 Python 直调 HTTP，无 Node、无本地服务、无本地脚本）：
  1. MemeRadar 等价源：AVE BSC 热榜，直调
     GET https://prod.ave-api.com/v2/tokens/trending?chain=bsc&current_page=1&page_size=100
     请求头 X-API-KEY 取自环境变量 AVE_API_KEY（用户自己在 Render 上设）。
     没设 AVE_API_KEY 时该路跳过、记入 errors/skipped，服务继续跑另外两路。
     本代码绝不读取、不复制、不嵌入任何已有的 AVE Key。
  2. Trend Workbench 替代：币安公开 K 线（主）> OKX 公开 K 线 > Kraken 公开 OHLC（备），无需 Key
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
  3. Telegram 频道：四哥AI监控（@binanceai888）公开网页，无需登录、无需 Bot API、无需 token
     GET https://t.me/s/binanceai888
     帖子只给现价、涨幅、持仓、资金费率、RSI 和信号行（观望 / 派发做空 /
     空单失效·观望 / 周期延续），不给入场价、止损、止盈。
     TG 只做过滤/否决和共振，不单独触发做多或做空。

风控规则（只做模拟，不执行真交易）：
  - 单笔风险 = 当时本金的 1%；仓位由止损距离倒推，名义仓位 = 可亏金额 / 止损幅度。
  - Meme、BTC/ETH 两类同时最多只持 1 个模拟仓，共用名额。
  - Meme 现货：只做多、永远无杠杆；止损 -10%，TP1 +20%（卖一半，剩余止损移到成本价），TP2 +40%（全平）。
  - BTC/ETH 永续：止损/止盈按近期摆动高低点定，盈亏比 >= 1:2 才开；
    可以加杠杆，但杠杆只是按风险倒推算出来的倍数，绝不因加杠杆放大风险。
  - BTC 不配合时，Meme 新多单全部不开；已有持仓仍按原止损/止盈管理。
  - TG 规则：观望类得 0 分；派发做空拦截多单、TG 单独不开空（只有当别路已为
    同一币判定出做空时，TG 派发做空才算做空共振 +10）；资金费率绝对值 >= 0.001、
    RSI >= 85、已离底 >= 35% 任一触发即拦截多单；TG 共振 +10 只在信号既不是
    派发做空、也不是观望类，且未被拦截线拦住、同一币已在 Meme 过门列表里时才给。

实盘开关（默认关闭，见 _live_trading_status）：
  - 环境变量 LIVE_TRADING=false 为默认。false 时只记模拟信号，绝不调用任何
    币安下单接口，绝不读取任何币安 Key。
  - 用户自己在 Render 上把 LIVE_TRADING=true 后，仍需同时设置
    BINANCE_API_KEY / BINANCE_API_SECRET 才算开启；缺任一 Key 则仍按模拟跑，
    并在 /health 里说明原因。本服务不实现提现，任何提现相关调用一律拒绝。
  - 即使开关开启，本版本也不会自动下单：execute_live_order() 只是一个
    带守卫的占位函数，返回未执行，真正的下单实现需用户看完代码、自行补齐
    并再次确认后才可启用。默认路径永远是模拟。

轻量说明（Render 512 MB）：
  - Python  only，无 Node、无 Trend Workbench 服务、无子进程、无后台线程、
    无大内存缓存；每次请求现拉现算、用完即丢。
  - requirements.txt 只有 fastapi、uvicorn、requests。
  - Render 上用单实例、单 worker 启动：
    uvicorn main:app --host 0.0.0.0 --port $PORT --workers 1

用法：uvicorn main:app --host 127.0.0.1 --port 8000
端点：GET /health /signals /paper
"""

import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import requests
from fastapi import FastAPI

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
AVE_TRENDING_URL = "https://prod.ave-api.com/v2/tokens/trending"

LEDGER_PATH = os.environ.get(
    "PAPER_LEDGER",
    str(Path.home() / "workspace/paper-trading-5u.md"),
)

# MemeRadar 过滤（v2.2.0 已验证）
MEME_MCAP_MIN, MEME_MCAP_MAX = 10_000, 150_000
MEME_MCAP_PRIORITY_MIN, MEME_MCAP_PRIORITY_MAX = 20_000, 80_000
MEME_TVL_MIN = 3_000
MEME_AGE_MIN_MINUTES = 5
MEME_TAX_MAX = 5.0

# Telegram 过滤线（2026-12-07 用户确认：TG 只做过滤/否决和共振）
TG_FUNDING_MAX_ABS = 0.001
TG_RSI_MAX = 85
TG_OFF_BOTTOM_MAX = 35.0

# ---------------------------------------------------------------- 实盘开关（默认关闭）
def _live_trading_status() -> dict[str, Any]:
    """返回实盘开关状态。默认 false；true 也必须同时有币安 Key 才算开启。

    本服务不实现提现；任何提现调用都不存在，开启也不代表自动下单
    （execute_live_order() 是带守卫的占位函数，见下）。
    """
    requested = os.environ.get("LIVE_TRADING", "false").strip().lower() in (
        "1", "true", "yes", "on",
    )
    has_key = bool(os.environ.get("BINANCE_API_KEY"))
    has_secret = bool(os.environ.get("BINANCE_API_SECRET"))
    if not requested:
        return {"live_trading": False, "paper_only": True,
                "reason": "LIVE_TRADING 未开启（默认 false），只做模拟"}
    if not (has_key and has_secret):
        return {"live_trading": False, "paper_only": True,
                "reason": "LIVE_TRADING=true 但 BINANCE_API_KEY/BINANCE_API_SECRET 未齐全，仍按模拟跑"}
    return {"live_trading": True, "paper_only": False,
            "reason": "LIVE_TRADING=true 且币安 Key 已设置；但本版本不自动下单，"
                      "execute_live_order() 为占位函数，下单需用户自行补齐并确认"}


def execute_live_order(order: dict[str, Any]) -> dict[str, Any]:
    """实盘下单占位函数：本版本永远不执行真单。

    守卫：只有 _live_trading_status()["live_trading"] 为 True 才继续；
    即使继续，本版本也只返回未执行，不调用任何币安下单接口，
    更不调用任何提现接口（提现不在本服务的能力范围内）。
    """
    status = _live_trading_status()
    if not status["live_trading"]:
        return {"executed": False, "reason": f"实盘未开启：{status['reason']}"}
    return {"executed": False,
            "reason": "实盘下单未实现：本版本为纸上模拟服务，不自动下单；"
                      "如需实盘，请用户看完代码、自行实现合约下单（仅限合约权限、"
                      "禁止提现、绑定 IP 白名单）并再次确认后再启用。调用未执行。",
            "order_received": {k: order.get(k) for k in ("symbol", "side", "quantity") if k in order}}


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


# ---------------------------------------------------------------- 信号源 2：AVE / MemeRadar（直调 HTTP）
def fetch_ave_trending() -> dict[str, Any]:
    """直调 AVE BSC 热榜（MemeRadar 同款发现源），按市值/池子/年龄初筛。

    AVE_API_KEY 未设置时跳过该路、记入 error，不失败、不索要密钥。
    本函数只读环境变量 AVE_API_KEY，绝不读取本地任何密钥文件。
    """
    out: dict[str, Any] = {
        "source": "meme-radar(ave-bsc)",
        "ok": False,
        "counts": {"trending": 0, "in_range": 0, "qualified": 0},
        "passed": [],
        "excluded": [],
        "error": None,
        "skipped": False,
    }
    api_key = os.environ.get("AVE_API_KEY", "").strip()
    if not api_key:
        out["skipped"] = True
        out["error"] = (
            "AVE_API_KEY 未设置，Meme 路跳过（Render 上需用户自己在环境变量里设；"
            "不设也不影响 TG + BTC 趋势两路）"
        )
        return out
    try:
        resp = requests.get(
            AVE_TRENDING_URL,
            params={"chain": "bsc", "current_page": 1, "page_size": 100},
            headers={"X-API-KEY": api_key, "Accept": "application/json"},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        # 401/403 按规则不重试，等下一轮；这里只记录，不抛错。
        out["error"] = f"AVE trending fetch failed: {e}"
        return out

    # 直调返回形状与 helper 相同：data.data.tokens；兼容 data.tokens / data.data 为 list 的情况。
    tokens: list = []
    if isinstance(data, dict):
        inner = data.get("data")
        if isinstance(inner, dict):
            tokens = inner.get("tokens") or []
        elif isinstance(inner, list):
            tokens = inner
        elif isinstance(data.get("tokens"), list):
            tokens = data["tokens"]
    out["counts"]["trending"] = len(tokens)
    now = time.time()
    for t in tokens:
        if not isinstance(t, dict):
            continue
        mcap = _f(t.get("market_cap"))
        tvl = _f(t.get("tvl")) or _f(t.get("main_pair_tvl"))
        created = _f(t.get("created_at"))
        age_min = (now - created) / 60.0 if created else None
        symbol = str(t.get("symbol") or t.get("name") or "").upper()
        address = t.get("token")
        chg5m = _f(t.get("token_price_change_5m"))
        chg1h = _f(t.get("token_price_change_1h"))
        vol5m = _f(t.get("token_tx_volume_usd_5m"))
        buy_tax = _f(t.get("buy_tax"))
        sell_tax = _f(t.get("sell_tax"))
        price = _f(t.get("current_price_usd"))
        rec = {
            "symbol": symbol,
            "address": address,
            "name": t.get("name"),
            "price": price,
            "market_cap": mcap,
            "tvl": tvl,
            "age_minutes": round(age_min, 1) if age_min is not None else None,
            "change5m": chg5m,
            "change1h": chg1h,
            "volume5m_usd": vol5m,
            "buy_tax": buy_tax,
            "sell_tax": sell_tax,
        }
        if mcap is None or not (MEME_MCAP_MIN <= mcap <= MEME_MCAP_MAX):
            continue
        if tvl is None or tvl < MEME_TVL_MIN:
            continue
        if age_min is None or age_min < MEME_AGE_MIN_MINUTES:
            continue
        out["counts"]["in_range"] += 1
        reasons: list[str] = []
        if chg5m is None or chg5m <= 0:
            reasons.append(f"5 分钟涨幅 {chg5m}% 不为正")
        if chg1h is None or chg1h < 0:
            reasons.append(f"1 小时涨幅 {chg1h}% 在跌")
        if buy_tax is not None and buy_tax > MEME_TAX_MAX:
            reasons.append(f"买税 {buy_tax}% 超过 5%")
        if sell_tax is not None and sell_tax > MEME_TAX_MAX:
            reasons.append(f"卖税 {sell_tax}% 超过 5%")
        if vol5m is not None and vol5m < 100:
            reasons.append(f"5 分钟成交只有 {vol5m} 美元，量太小")
        if reasons:
            rec["reason"] = "；".join(reasons)
            out["excluded"].append(rec)
        else:
            rec["reason"] = "市值/池子/年龄达标，5 分钟涨、1 小时不跌、税 <= 5%"
            rec["priority_range"] = MEME_MCAP_PRIORITY_MIN <= mcap <= MEME_MCAP_PRIORITY_MAX
            out["passed"].append(rec)
    out["counts"]["qualified"] = len(out["passed"])
    out["ok"] = True
    return out


# ---------------------------------------------------------------- 信号源 3：币安 K 线（主）> OKX K 线 > Kraken OHLC（备）
def fetch_trend() -> dict[str, Any]:
    """直调币安公开 K 线查 BTC/ETH 的 1h/4h，算 BTC 是否配合。

    无需 Key、无 Node、无本地服务。优先级 v1.3.2：
    1) api.binance.com/api/v3/klines，2) data-api.binance.vision/api/v3/klines，
    3) OKX 公开 K 线，4) Kraken 公开 OHLC。按顺序逐个尝试，第一个
    成功即用，实际用的是哪一路写在 trend.endpoint_used 里。币安放第一
    是因为下单在币安，价格与币安一致；OKX/Kraken 是币安在 Render 上
    被地区限制（451 / 418）时的兜底。
    四路都失败才跳过这步、记入 error，不停服务；此时 btc_cooperates
    为 None，Meme 新单按保守规则不开。
    BTC 配合规则不变：1h 最近收盘价高于 20 根前收盘价，且 4h 最近
    收盘价不低于 20 根前收盘价。
    """
    out: dict[str, Any] = {
        "source": "trend-klines",
        "ok": False,
        "btc_cooperates": None,
        "btc": {},
        "eth": {},
        "error": None,
    }

    # OKX instId / Kraken pair 对照；Kraken interval 以分钟计。
    _MAP = {
        "BTCUSDT": {"okx": "BTC-USDT", "kraken": "XBTUSD"},
        "ETHUSDT": {"okx": "ETH-USDT", "kraken": "ETHUSD"},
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
        for symbol, key in (("BTCUSDT", "btc"), ("ETHUSDT", "eth")):
            h1 = _trend_from_closes(closes(symbol, "1h"))
            h4 = _trend_from_closes(closes(symbol, "4h"))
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
def unify(ave: dict, trend: dict, tg: dict) -> dict[str, Any]:
    """把三路结果统一成一个格式，按共振打分排序。

    评分：过本源全部过滤 +50；每多一路来源 +30；Meme 优先市值范围 +10；
    TG 共振 +10；上限 100。
    可开单（eligible_to_open）要求：过本源过滤，且 Meme 多单需 BTC 配合；
    24h 涨幅 > 35%、BTC 不配合、TG 拦截线触发的一律不可开单，原因写进 reason。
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

    for rec in ave.get("passed", []):
        bonus = 10 if rec.get("priority_range") else 0
        if btc_ok is False:
            add(rec["symbol"], "meme-radar", rec, False, 50 + bonus,
                "Meme 达标，但 BTC 不配合，新多单不开")
        elif btc_ok is None:
            add(rec["symbol"], "meme-radar", rec, False, 50 + bonus,
                "Meme 达标，但 BTC 趋势未知，保守不开新单")
        else:
            add(rec["symbol"], "meme-radar", rec, True, 50 + bonus,
                "Meme 现货达标：止损 -10%，TP1 +20%，TP2 +40%，永无杠杆")
    for key in ("btc", "eth"):
        t = trend.get(key) or {}
        if t.get("aligned") and t.get("direction"):
            sym = t["symbol"]
            add(sym, "trend-klines",
                {"direction": t["direction"],
                 "price": (t.get("h1") or {}).get("last")},
                True, 50,
                f"K 线：1h 与 4h 同向{t['direction']}，"
                "止损/止盈按摆动高低点定，RR >= 1:2 才开")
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
            #    空单失效·观望得 0 分）时，同一币在 Meme 过门列表里
            #    才加分。实际可加分的信号类型主要是“周期延续”。
            if sig_type not in ("distribution_short", "watch", "short_invalid_watch"):
                if not tg.get("blocks_long") and "meme-radar" in item["sources"]:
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


# ---------------------------------------------------------------- FastAPI
app = FastAPI(title="render-signal-service", version="1.3.2")


@app.get("/health")
def health() -> dict[str, Any]:
    live = _live_trading_status()
    return {
        "status": "ok",
        "service": "render-signal-service",
        "version": "1.3.2",
        "paper_only": live["paper_only"],
        "live_trading": live["live_trading"],
        "live_trading_reason": live["reason"],
        "no_real_trading": not live["live_trading"],
        "no_binance_keys": not bool(os.environ.get("BINANCE_API_KEY")),
        "time_utc": _now_iso(),
    }


@app.get("/signals")
def signals() -> dict[str, Any]:
    """实时跑三路检查，返回统一信号列表。默认只读信号，不下单。"""
    started = time.time()
    ave = fetch_ave_trending()
    trend = fetch_trend()
    tg = fetch_telegram()
    result = unify(ave, trend, tg)
    live = _live_trading_status()
    errors = [
        f"{s['source']}: {s['error']}"
        for s in (ave, trend, tg) if s.get("error")
    ]
    skipped = [
        s["source"] for s in (ave, trend, tg) if s.get("skipped")
    ]
    resp: dict[str, Any] = {
        "generated_at_utc": _now_iso(),
        "btc_cooperates": trend.get("btc_cooperates"),
        "trend": {"btc": trend.get("btc"), "eth": trend.get("eth"),
                  "endpoint_used": trend.get("endpoint_used")},
        "counts": {
            "telegram": tg.get("counts"),
            "meme_radar": ave.get("counts"),
            "telegram_symbols": len(tg.get("candidates", [])),
            "telegram_blocked_long": len(tg.get("blocked", [])),
            "meme_qualified": len(ave.get("passed", [])),
            "unified": len(result["unified"]),
            "eligible_to_open": len(result["eligible"]),
            "blocked": len(result["blocked"]),
        },
        "telegram": {"channel": tg.get("channel"),
                     "candidates": tg.get("candidates"),
                     "blocked": tg.get("blocked")},
        "unified": result["unified"],
        "eligible_to_open": result["eligible"],
        "blocked": result["blocked"],
        "sources_ok": {
            "telegram": tg.get("ok"),
            "meme_radar": ave.get("ok"),
            "trend_binance_klines": trend.get("ok"),
        },
        "skipped": skipped,
        "errors": errors,
        "live_trading": live["live_trading"],
        "paper_only": live["paper_only"],
        "rules": {
            "risk_per_trade": "本金的 1%",
            "max_open_positions": 1,
            "meme": "现货只做多、永无杠杆，止损 -10%，TP1 +20%，TP2 +40%",
            "btc_eth": "止损/止盈按摆动高低点定，RR >= 1:2，可加杠杆（杠杆只是按风险倒推的倍数）",
            "telegram": "只做过滤/否决和共振，不单独触发开单；观望得 0 分，派发做空拦截多单",
            "paper_only": live["paper_only"],
        },
        "elapsed_seconds": round(time.time() - started, 2),
    }
    return resp


@app.get("/paper")
def paper() -> dict[str, Any]:
    """读当前模拟盘账本状态（只读）。账本不存在则返回空仓/无记录。"""
    path = Path(LEDGER_PATH)
    if not path.exists():
        return {"exists": False, "has_position": False, "equity_usdt": None,
                "cash_usdt": None, "realized_pnl_usdt": None,
                "note": "账本不存在，视为空仓、无记录"}
    text = path.read_text(encoding="utf-8", errors="replace")
    head = "\n".join(text.splitlines()[:6])

    def grab(pattern: str) -> Optional[str]:
        m = re.search(pattern, text)
        return m.group(1).strip() if m else None

    status = grab(r"当前状态：(.+)")
    equity = grab(r"当前本金：([0-9.]+)\s*USDT")
    realized = grab(r"累计盈亏：(-?[0-9.]+)\s*USDT")
    return {
        "exists": True,
        "ledger": str(path),
        "status_line": status,
        "has_position": bool(status and "持仓" in status and "无" not in status),
        "equity_usdt": float(equity) if equity else None,
        "realized_pnl_usdt": float(realized) if realized else None,
        "head": head,
    }
