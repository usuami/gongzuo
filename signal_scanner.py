"""v2.0 阶段 1：把 OKX 行情接到评分引擎。只读行情，不下单、不写库。"""
from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional

import market_router
import signal_engine

_SCAN = {"at": 0.0, "data": None}
_SCAN_LOCK = threading.Lock()


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def btc_context() -> dict[str, Any]:
    try:
        return signal_engine.market_context(market_router.cached_candles("BTCUSDT", "1h", 100),
                                            market_router.cached_candles("BTCUSDT", "4h", 100))
    except Exception as exc:
        return {"ok": False, "direction": None, "cooperates": None, "error": str(exc)}


def score_live(symbol: str, btc: Optional[dict[str, Any]] = None, derivs: bool = True,
               threshold: Optional[float] = None) -> dict[str, Any]:
    """拉 K 线（必要时拉 OI/资金费率）并评分。任何数据异常都以结果形式返回，不抛出。"""
    symbol = market_router.normalize_symbol(symbol)
    try:
        h1 = market_router.cached_candles(symbol, "1h", 100)
        h4 = market_router.cached_candles(symbol, "4h", 100)
    except Exception as exc:
        return {"ok": False, "symbol": symbol, "eligible": False, "score": 0, "gates": [],
                "reason": f"行情不可用：{exc}"}
    btc = btc if btc is not None else btc_context()
    funding = oi = None
    errors = []
    if derivs:
        try:
            funding = market_router.get_funding_rate(symbol)
        except Exception as exc:
            errors.append(f"funding: {exc}")
        try:
            oi = signal_engine.oi_change_pct(market_router.get_oi_history(symbol, "1H", 12), 4)
        except Exception as exc:
            errors.append(f"oi: {exc}")
    res = signal_engine.score_symbol(symbol, h1, h4, btc, funding, oi,
                                     is_btc=(symbol == "BTCUSDT"), threshold=threshold)
    if errors:
        res["data_errors"] = errors
    return res


def scan(force: bool = False, max_symbols: Optional[int] = None) -> dict[str, Any]:
    """扫描流动性币池，两阶段：先用 K 线粗评，再对接近门槛的候选补 OI/资金费率精评。结果缓存。"""
    ttl = _env_int("SCAN_CACHE_SECONDS", 120)
    with _SCAN_LOCK:
        if not force and _SCAN["data"] and time.time() - _SCAN["at"] < ttl:
            return {**_SCAN["data"], "cached": True}
        started = time.time()
        thr = signal_engine.min_score()
        limit = max_symbols or _env_int("SCAN_MAX_SYMBOLS", 40)
        out: dict[str, Any] = {"engine": "v2.0-phase1", "min_score": thr, "ok": False, "cached": False}
        try:
            universe = market_router.get_liquid_universe()
        except Exception as exc:
            out["error"] = f"流动性币池获取失败：{exc}"
            return out
        symbols = [u["symbol"] for u in universe[:limit]]
        if "BTCUSDT" not in symbols and any(u["symbol"] == "BTCUSDT" for u in universe):
            symbols.append("BTCUSDT")
        btc = btc_context()
        workers = max(1, min(8, _env_int("SCAN_WORKERS", 4)))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            stage1 = list(ex.map(lambda s: score_live(s, btc, derivs=False), symbols))
            need = [r["symbol"] for r in stage1 if r.get("direction") and r.get("score", 0) >= thr - 15]
            stage2 = {r["symbol"]: r for r in ex.map(lambda s: score_live(s, btc, derivs=True), need)}
        results = [stage2.get(r["symbol"], r) for r in stage1]
        directional = sorted((r for r in results if r.get("direction")), key=lambda r: -r.get("score", 0))
        out.update({
            "ok": True, "generated_at": time.time(), "btc": btc,
            "universe_size": len(universe), "scanned": len(symbols),
            "liquidity_rules": {"min_24h_usdt": market_router._env_f("LIQ_MIN_24H_USDT", 20_000_000),
                                "max_spread_bps": market_router._env_f("LIQ_MAX_SPREAD_BPS", 8)},
            "no_direction": sum(1 for r in results if r.get("ok") and not r.get("direction")),
            "failed": [{"symbol": r["symbol"], "reason": r.get("reason")} for r in results if not r.get("ok")],
            "eligible": [r for r in directional if r.get("eligible")],
            "ranked": directional[:20],
            "elapsed_seconds": round(time.time() - started, 2),
        })
        _SCAN.update(at=time.time(), data=out)
        return out


def webhook_gate(symbol: str, direction: str) -> dict[str, Any]:
    """webhook 开仓前的 v2 门槛：流动性 + 评分方向一致 + 无硬性拦截 + 分数达标。"""
    symbol = market_router.normalize_symbol(symbol)
    try:
        ok, why, liq = market_router.liquidity_ok(symbol)
    except Exception as exc:
        return {"ok": False, "reason": f"流动性检查失败，保守拒绝：{exc}"}
    if not ok:
        return {"ok": False, "reason": f"不满足流动性条件：{why}", "liquidity": liq}
    res = score_live(symbol, derivs=True)
    if not res.get("ok"):
        return {"ok": False, "reason": f"v2 评分不可用，保守拒绝：{res.get('reason')}", "score": res}
    if res.get("direction") != direction:
        return {"ok": False, "reason": f"v2 评分方向 {res.get('direction')} 与信号方向 {direction} 不一致", "score": res}
    if res.get("gates"):
        return {"ok": False, "reason": "v2 硬性拦截：" + "；".join(res["gates"]), "score": res}
    if res["score"] < res["min_score"]:
        return {"ok": False, "reason": f"v2 评分 {res['score']} 低于门槛 {res['min_score']:g}", "score": res}
    return {"ok": True, "reason": "ok", "score": res, "liquidity": liq}
