"""OKX-only public market-data and instrument metadata router (paper trading only)."""
from __future__ import annotations
import time
import requests
OKX = "https://www.okx.com"
_TIMEOUT = 12
_UNIVERSE = {"at": 0.0, "items": {}}
def _get(url, params=None):
    r=requests.get(url, params=params, timeout=_TIMEOUT); r.raise_for_status(); return r.json()
def normalize_symbol(symbol: str) -> str:
    s=str(symbol or "").strip().upper()
    if s.endswith("-USDT-SWAP"): return s[:-10] + "USDT"
    if s.endswith("-USDT"): return s[:-5] + "USDT"
    return s.replace("/", "").replace("-", "")
def get_okx_universe(force=False):
    now=time.time()
    if not force and _UNIVERSE["items"] and now-_UNIVERSE["at"]<600: return _UNIVERSE["items"]
    data=_get(OKX+"/api/v5/public/instruments", {"instType":"SWAP"})
    if data.get("code")!="0": raise RuntimeError("OKX instruments: "+str(data.get("msg")))
    items={}
    for x in data.get("data",[]):
        inst=x.get("instId","")
        if x.get("state")=="live" and x.get("settleCcy")=="USDT" and inst.endswith("-USDT-SWAP") and x.get("ctType","linear")=="linear":
            sym=normalize_symbol(inst); items[sym]={**x,"symbol":sym,"instId":inst,"exchange":"OKX"}
    if not items: raise RuntimeError("OKX 未返回可用 USDT 线性永续合约")
    _UNIVERSE.update(at=now,items=items); return items
def get_instrument(symbol: str):
    s=normalize_symbol(symbol); item=get_okx_universe().get(s)
    if not item: raise ValueError(f"{s} 不在 OKX 在线 USDT 永续合约列表")
    return item
def get_candles(symbol: str, interval="1h", limit=100):
    inst=get_instrument(symbol)["instId"]; bar={"1h":"1H","4h":"4H","15m":"15m","5m":"5m"}.get(interval,interval)
    data=_get(OKX+"/api/v5/market/candles",{"instId":inst,"bar":bar,"limit":str(min(int(limit),300))})
    if data.get("code")!="0": raise RuntimeError("OKX candles: "+str(data.get("msg")))
    rows=[]
    for r in reversed(data.get("data",[])):
        if len(r)<9 or str(r[8])!="1": continue
        rows.append({"time":int(r[0]),"open":float(r[1]),"high":float(r[2]),"low":float(r[3]),"close":float(r[4]),"volume":float(r[5]),"closed":True,"source":"OKX"})
    if len(rows)<21: raise RuntimeError(f"OKX {normalize_symbol(symbol)} {interval} 已收盘K线不足21根")
    return rows
def routed_candles(symbol: str, interval="1h", limit=100):
    """OKX only. Never substitute another exchange; errors stop new entries."""
    try:
        return get_candles(symbol, interval, limit)
    except Exception as exc:
        raise RuntimeError(f"OKX 行情不可用，停止新开仓：{exc}") from exc

def instrument_size_rules(symbol: str):
    x=get_instrument(symbol)
    return {"instId":x["instId"],"ctVal":float(x.get("ctVal") or 1),"ctValCcy":x.get("ctValCcy") or normalize_symbol(symbol)[:-4],"baseCcy":x.get("baseCcy") or normalize_symbol(symbol)[:-4],"lotSz":float(x.get("lotSz") or 1),"minSz":float(x.get("minSz") or 1),"tickSz":float(x.get("tickSz") or 0.00000001),"ctMult":float(x.get("ctMult") or 1)}


# ---------------------------------------------------------------- v2.0 阶段 1：流动性币池 / 资金费率 / 持仓量
import os as _os
import threading as _th
_CACHE: dict = {}
_CACHE_LOCK = _th.Lock()


def _env_f(name: str, default: float) -> float:
    try:
        return float(_os.environ.get(name, default))
    except (TypeError, ValueError):
        return float(default)


def _cached(key, ttl, fn):
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _CACHE_LOCK:
        _CACHE[key] = (now, val)
    return val


def get_tickers(force=False):
    """OKX 全部 SWAP 行情（一次请求），缓存 60 秒。"""
    def load():
        data = _get(OKX + "/api/v5/market/tickers", {"instType": "SWAP"})
        if data.get("code") != "0":
            raise RuntimeError("OKX tickers: " + str(data.get("msg")))
        return {normalize_symbol(x["instId"]): x for x in data.get("data", []) if x.get("instId", "").endswith("-USDT-SWAP")}
    if force:
        with _CACHE_LOCK:
            _CACHE.pop("tickers", None)
    return _cached("tickers", 60, load)


def liquidity_of(symbol: str):
    """返回 24h 名义成交额(USDT)与买卖价差(bps)；取不到返回 None。"""
    t = get_tickers().get(normalize_symbol(symbol))
    if not t:
        return None
    try:
        last, bid, ask = float(t["last"]), float(t["bidPx"]), float(t["askPx"])
        notional = float(t.get("volCcy24h") or 0) * last  # 线性合约 volCcy24h 为基础币数量
        mid = (bid + ask) / 2
        return {"notional_24h_usdt": notional, "spread_bps": (ask - bid) / mid * 1e4 if mid > 0 else None, "last": last}
    except (KeyError, TypeError, ValueError):
        return None


MODE_PROVIDER = None  # main.py 注册：返回当前交易模式 paper / demo / live（没注册时按旧口径）


def liquidity_live_min() -> float:
    """实盘档的 24h 成交额门槛（LIQ_MIN_24H_USDT_LIVE，默认 2000 万）。晋级统计也用它划“实盘宇宙”。"""
    return _env_f("LIQ_MIN_24H_USDT_LIVE", 20_000_000)


def liquidity_min() -> float:
    """24h 成交额门槛，按交易模式分档（v2.0.0-p18）：
    live → LIQ_MIN_24H_USDT_LIVE（默认 2000 万，不受放宽影响）；
    paper / demo → LIQ_MIN_24H_USDT（默认 500 万），让模拟环境多攒样本；
    没注册模式（单测 / 旧调用）→ LIQ_MIN_24H_USDT（默认 2000 万，和以前一样）。
    买卖价差门槛 LIQ_MAX_SPREAD_BPS 各档一致，小币价差大会被它挡掉。"""
    mode = MODE_PROVIDER() if MODE_PROVIDER else None
    if mode is None:
        return _env_f("LIQ_MIN_24H_USDT", 20_000_000)
    if mode == "live":
        return liquidity_live_min()
    return _env_f("LIQ_MIN_24H_USDT", 5_000_000)


def liquidity_ok(symbol: str):
    """(是否合格, 原因, 指标)。门槛：liquidity_min()（按交易模式分档）、LIQ_MAX_SPREAD_BPS(默认 8)。"""
    min_n, max_sp = liquidity_min(), _env_f("LIQ_MAX_SPREAD_BPS", 8)
    liq = liquidity_of(symbol)
    if not liq:
        return False, "无 OKX 行情，无法判断流动性", None
    if liq["notional_24h_usdt"] < min_n:
        return False, f"24h 成交额 {liq['notional_24h_usdt']:,.0f} USDT 低于门槛 {min_n:,.0f}", liq
    if liq["spread_bps"] is None or liq["spread_bps"] > max_sp:
        return False, f"买卖价差 {liq['spread_bps']} bps 高于门槛 {max_sp:g}", liq
    return True, "ok", liq


def get_liquid_universe(limit=None):
    """在线 USDT 永续中满足流动性门槛的币，按 24h 成交额降序。"""
    live = get_okx_universe()
    out = []
    for sym, t in get_tickers().items():
        if sym not in live:
            continue
        ok, _, liq = liquidity_ok(sym)
        if ok:
            out.append({"symbol": sym, **liq})
    out.sort(key=lambda x: -x["notional_24h_usdt"])
    return out[:limit] if limit else out


def cached_candles(symbol: str, interval="1h", limit=100, ttl=45):
    return _cached(("c", normalize_symbol(symbol), interval, limit), ttl, lambda: routed_candles(symbol, interval, limit))


def get_funding_rate(symbol: str):
    """当期资金费率（每 8h，小数）。"""
    inst = get_instrument(symbol)["instId"]
    def load():
        d = _get(OKX + "/api/v5/public/funding-rate", {"instId": inst})
        if d.get("code") != "0" or not d.get("data"):
            raise RuntimeError("OKX funding: " + str(d.get("msg")))
        return float(d["data"][0]["fundingRate"])
    return _cached(("f", inst), 300, load)


def get_oi_history(symbol: str, period="1H", limit=12):
    """OKX 合约持仓量历史，返回时间升序 [{time, oi, oi_ccy, oi_usd}]。"""
    inst = get_instrument(symbol)["instId"]
    def load():
        d = _get(OKX + "/api/v5/rubik/stat/contracts/open-interest-history", {"instId": inst, "period": period, "limit": str(limit)})
        if d.get("code") != "0" or not d.get("data"):
            raise RuntimeError("OKX OI history: " + str(d.get("msg")))
        rows = [{"time": int(r[0]), "oi": float(r[1]), "oi_ccy": float(r[2]), "oi_usd": float(r[3])} for r in d["data"] if len(r) >= 4]
        rows.sort(key=lambda x: x["time"])
        return rows
    return _cached(("oi", inst, period, limit), 300, load)


# ---------------------------------------------------------------- v2.0 阶段 3：历史数据（仅回测使用）
def _get_retry(path, params, tries=4):
    for n in range(tries):
        try:
            d = _get(OKX + path, params)
            if d.get("code") == "0":
                return d.get("data", [])
            err = f"{d.get('code')}: {d.get('msg')}"
        except Exception as exc:
            err = str(exc)
        time.sleep(1.0 * (n + 1))  # 限速或临时故障时退避
    raise RuntimeError(f"OKX {path} 失败：{err}")


def get_history_candles(symbol: str, interval: str, start_ms: int, pause=0.15):
    """从 start_ms 到现在的全部已收盘 K 线，时间升序。"""
    inst = get_instrument(symbol)["instId"]
    bar = {"1h": "1H", "4h": "4H", "1d": "1Dutc"}[interval]  # 日线用 UTC 日界（OKX 默认 1D 是东八区日界）
    rows, after = {}, None
    while True:
        params = {"instId": inst, "bar": bar, "limit": "300"}
        if after:
            params["after"] = str(after)
        data = _get_retry("/api/v5/market/history-candles", params)
        if not data:
            break
        for r in data:
            if len(r) >= 9 and str(r[8]) == "1" and int(r[0]) >= start_ms:
                rows[int(r[0])] = {"time": int(r[0]), "open": float(r[1]), "high": float(r[2]),
                                   "low": float(r[3]), "close": float(r[4]), "volume": float(r[5])}
        oldest = min(int(r[0]) for r in data)
        if oldest <= start_ms or (after and oldest >= after):
            break
        after = oldest
        time.sleep(pause)
    return [rows[t] for t in sorted(rows)]


def get_funding_history(symbol: str, start_ms: int, pause=0.25):
    """已结算资金费率 [(时间ms, 费率)]，时间升序。OKX 只提供大约最近 3 个月。"""
    inst = get_instrument(symbol)["instId"]
    rows, after = {}, None
    while True:
        params = {"instId": inst, "limit": "100"}
        if after:
            params["after"] = str(after)
        data = _get_retry("/api/v5/public/funding-rate-history", params)
        if not data:
            break
        for r in data:
            rows[int(r["fundingTime"])] = float(r.get("realizedRate") or r["fundingRate"])
        oldest = min(int(r["fundingTime"]) for r in data)
        if oldest <= start_ms or (after and oldest >= after):
            break
        after = oldest
        time.sleep(pause)
    return sorted((t, v) for t, v in rows.items() if t >= start_ms)
