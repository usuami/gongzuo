"""NEXUS Binance USDT-M Futures fee module.

Read-only endpoints only:
- GET /fees
- GET /fees/trades?symbol=BTCUSDT&limit=20 (requires X-Admin-Token)

Environment:
- BINANCE_API_KEY
- BINANCE_API_SECRET
- NEXUS_ADMIN_TOKEN (protects account trade-history endpoint)
- BINANCE_FAPI_BASE (optional; defaults to https://fapi.binance.com)

No order-placement, leverage-setting, or withdrawal functions exist in this module.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query

router = APIRouter()
_ALLOWED_SYMBOLS = {"BTCUSDT", "ETHUSDT"}
_CACHE_TTL_SECONDS = 300
# Reference only. Never labelled as the user's actual account rate.
_REFERENCE_MAKER_RATE = 0.0002
_REFERENCE_TAKER_RATE = 0.0005
_CACHE: dict[str, dict[str, Any]] = {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _credentials() -> tuple[str, str]:
    key = os.environ.get("BINANCE_API_KEY", "").strip()
    secret = os.environ.get("BINANCE_API_SECRET", "").strip()
    return key, secret


def _signed_get(path: str, params: dict[str, Any]) -> Any:
    key, secret = _credentials()
    if not key or not secret:
        raise RuntimeError("未配置 BINANCE_API_KEY / BINANCE_API_SECRET")
    body = dict(params)
    body["timestamp"] = int(time.time() * 1000)
    body["recvWindow"] = 5000
    query = urllib.parse.urlencode(body)
    signature = hmac.new(
        secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    base = os.environ.get(
        "BINANCE_FAPI_BASE", "https://fapi.binance.com"
    ).rstrip("/")
    url = f"{base}{path}?{query}&signature={signature}"
    req = urllib.request.Request(
        url,
        headers={
            "X-MBX-APIKEY": key,
            "Accept": "application/json",
            "User-Agent": "NEXUS-QUANT-fee-reader/1.0",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as response:
            import json
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"Binance HTTP {exc.code}: {detail}") from None
    except Exception as exc:
        raise RuntimeError(f"Binance API 请求失败: {type(exc).__name__}: {exc}") from None
    if isinstance(data, dict) and data.get("code") not in (None, 0):
        raise RuntimeError(
            f"Binance API {data.get('code')}: {data.get('msg', 'unknown error')}"
        )
    return data


def get_fee_rates(symbol: str, refresh: bool = False) -> dict[str, Any]:
    """Return actual account commission rates, or clearly marked reference rates."""
    symbol = symbol.strip().upper()
    if symbol not in _ALLOWED_SYMBOLS:
        raise ValueError("当前仅支持 BTCUSDT / ETHUSDT")
    now = time.time()
    cached = _CACHE.get(symbol)
    if cached and not refresh and now - cached["_cached_at"] < _CACHE_TTL_SECONDS:
        return {k: v for k, v in cached.items() if k != "_cached_at"}

    key, secret = _credentials()
    error = None
    if key and secret:
        try:
            data = _signed_get(
                "/fapi/v1/commissionRate", {"symbol": symbol}
            )
            maker = float(data["makerCommissionRate"])
            taker = float(data["takerCommissionRate"])
            if maker < 0 or taker < 0:
                raise ValueError("Binance returned a negative commission rate")
            result = {
                "symbol": symbol,
                "maker_rate": maker,
                "taker_rate": taker,
                "maker_rate_percent": round(maker * 100, 6),
                "taker_rate_percent": round(taker * 100, 6),
                "source": "binance_account_actual",
                "actual": True,
                "updated_at_utc": _now_iso(),
                "error": None,
                "_cached_at": now,
            }
            _CACHE[symbol] = result
            return {k: v for k, v in result.items() if k != "_cached_at"}
        except Exception as exc:
            error = str(exc)[:400]
    else:
        error = "未配置 BINANCE_API_KEY / BINANCE_API_SECRET"

    result = {
        "symbol": symbol,
        "maker_rate": _REFERENCE_MAKER_RATE,
        "taker_rate": _REFERENCE_TAKER_RATE,
        "maker_rate_percent": _REFERENCE_MAKER_RATE * 100,
        "taker_rate_percent": _REFERENCE_TAKER_RATE * 100,
        "source": "vip0_reference_only_not_account_verified",
        "actual": False,
        "updated_at_utc": _now_iso(),
        "error": error,
        "_cached_at": now,
    }
    _CACHE[symbol] = result
    return {k: v for k, v in result.items() if k != "_cached_at"}


def estimate_market_round_trip_fee(
    symbol: str, notional_usdt: float
) -> dict[str, Any]:
    """Estimate MARKET entry + MARKET exit fees using the account Taker rate."""
    rates = get_fee_rates(symbol)
    notional = max(0.0, float(notional_usdt))
    rate = float(rates["taker_rate"])
    one_side = notional * rate
    return {
        "fee_rate_source": rates["source"],
        "fee_rate_actual": rates["actual"],
        "maker_rate": rates["maker_rate"],
        "taker_rate": rates["taker_rate"],
        "open_fee_estimate_usdt": round(one_side, 8),
        "close_fee_estimate_usdt": round(one_side, 8),
        "round_trip_fee_estimate_usdt": round(one_side * 2, 8),
        "fee_rate_updated_at_utc": rates["updated_at_utc"],
        "fee_rate_error": rates.get("error"),
        "fee_note": (
            "按市价 Taker 开仓+平仓估算；不含资金费、滑点；"
            "实际成交手续费以 Binance userTrades 的 commission 为准"
        ),
    }


@router.get("/fees")
def fees(refresh: bool = Query(False)) -> dict[str, Any]:
    """Read the account's BTC/ETH USDT-M futures Maker/Taker commission rates."""
    rows = [get_fee_rates(symbol, refresh=refresh) for symbol in sorted(_ALLOWED_SYMBOLS)]
    return {
        "ok": any(row["actual"] for row in rows),
        "account_keys_present": all(_credentials()),
        "symbols": rows,
        "calculation": (
            "市价开仓+市价平仓按账户 Taker 费率估算；"
            "不含资金费和滑点。actual=false 表示不是账户实测费率。"
        ),
        "updated_at_utc": _now_iso(),
    }


@router.get("/fees/trades")
def fee_trades(
    symbol: str = Query("BTCUSDT"),
    limit: int = Query(20, ge=1, le=100),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> dict[str, Any]:
    """Read recent actual fills and commission amounts; protected by admin token."""
    expected = os.environ.get("NEXUS_ADMIN_TOKEN", "")
    if not expected or not x_admin_token or not hmac.compare_digest(
        x_admin_token, expected
    ):
        raise HTTPException(status_code=401, detail="管理令牌不正确或未配置")
    symbol = symbol.strip().upper()
    if symbol not in _ALLOWED_SYMBOLS:
        raise HTTPException(status_code=400, detail="仅支持 BTCUSDT / ETHUSDT")
    try:
        rows = _signed_get(
            "/fapi/v1/userTrades", {"symbol": symbol, "limit": limit}
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
    # Return only fields needed for fee reconciliation; never return API credentials.
    trades = [
        {
            "id": row.get("id"),
            "orderId": row.get("orderId"),
            "time": row.get("time"),
            "price": row.get("price"),
            "qty": row.get("qty"),
            "quoteQty": row.get("quoteQty"),
            "commission": row.get("commission"),
            "commissionAsset": row.get("commissionAsset"),
            "maker": row.get("maker"),
            "realizedPnl": row.get("realizedPnl"),
        }
        for row in rows
    ]
    return {
        "ok": True,
        "symbol": symbol,
        "count": len(trades),
        "trades": trades,
        "note": (
            "commission 与 commissionAsset 是币安实际成交手续费及其资产单位；"
            "若手续费以 BNB 等资产扣除，不应直接当作 USDT。"
        ),
    }
