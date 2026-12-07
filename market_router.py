"""OKX-first public market-data and instrument metadata router (paper trading only)."""
from __future__ import annotations
import time
import requests
OKX = "https://www.okx.com"
BINANCE = "https://fapi.binance.com"
_TIMEOUT = 12
_UNIVERSE = {"at": 0.0, "items": {}}
_BINFO = {"at": 0.0, "items": {}}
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
def get_binance_universe(force=False):
    now=time.time()
    if not force and _BINFO["items"] and now-_BINFO["at"]<1800: return _BINFO["items"]
    data=_get(BINANCE+"/fapi/v1/exchangeInfo"); items={}
    for x in data.get("symbols",[]):
        if x.get("status")!="TRADING" or x.get("quoteAsset")!="USDT" or x.get("contractType")!="PERPETUAL": continue
        x["filters"]={f.get("filterType"):f for f in x.get("filters",[])}; items[x["symbol"]]=x
    _BINFO.update(at=now,items=items); return items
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
def get_binance_candles(symbol: str, interval="1h", limit=100):
    s=normalize_symbol(symbol)
    if s not in get_binance_universe(): raise ValueError(f"Binance Futures 没有 {s} 对应 USDT 永续，备用行情不可用")
    data=_get(BINANCE+"/fapi/v1/klines",{"symbol":s,"interval":interval,"limit":min(int(limit),1500)})
    now=int(time.time()*1000); rows=[]
    for r in data:
        if len(r)<7 or int(r[6])>=now: continue
        rows.append({"time":int(r[0]),"open":float(r[1]),"high":float(r[2]),"low":float(r[3]),"close":float(r[4]),"volume":float(r[5]),"closed":True,"source":"Binance"})
    if len(rows)<21: raise RuntimeError(f"Binance {s} {interval} 已收盘K线不足21根")
    return rows
def routed_candles(symbol: str, interval="1h", limit=100):
    errors=[]
    try: return get_candles(symbol,interval,limit)
    except Exception as e: errors.append("OKX: "+str(e))
    try: return get_binance_candles(symbol,interval,limit)
    except Exception as e: errors.append("Binance: "+str(e))
    raise RuntimeError("OKX 与 Binance 合约行情均不可用；停止新开仓。 "+" | ".join(errors))
def instrument_size_rules(symbol: str):
    x=get_instrument(symbol)
    return {"instId":x["instId"],"ctVal":float(x.get("ctVal") or 1),"ctValCcy":x.get("ctValCcy") or normalize_symbol(symbol)[:-4],"baseCcy":x.get("baseCcy") or normalize_symbol(symbol)[:-4],"lotSz":float(x.get("lotSz") or 1),"minSz":float(x.get("minSz") or 1),"tickSz":float(x.get("tickSz") or 0.00000001),"ctMult":float(x.get("ctMult") or 1)}
