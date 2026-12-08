"""Deterministic, fee-aware OHLC backtest for the current balanced paper strategy.
Uses only supplied closed candles; no future data is used for signal generation.
"""
from __future__ import annotations
from bisect import bisect_right
from math import isfinite

RISK_PCT = 0.04
MAX_LEVERAGE = 20.0
MAX_POSITIONS = 5
TAKER_FEE_PER_SIDE = 0.0005
SLIPPAGE_PER_SIDE = 0.0002

def _valid(rows):
    out=[]
    for x in rows or []:
        try:
            t=int(x["time"]); o=float(x["open"]); h=float(x["high"]); l=float(x["low"]); c=float(x["close"])
            if t>0 and all(isfinite(v) and v>0 for v in (o,h,l,c)) and h>=max(o,c) and l<=min(o,c):
                out.append({"time":t,"open":o,"high":h,"low":l,"close":c})
        except (KeyError,TypeError,ValueError):
            continue
    return sorted(out,key=lambda x:x["time"])

def run_backtest(symbol, candles_1h, candles_4h, initial_equity=10.0):
    h1=_valid(candles_1h); h4=_valid(candles_4h)
    if len(h1)<60 or len(h4)<21:
        return {"ok":False,"symbol":symbol,"reason":"历史已收盘K线不足：至少需要60根1H和21根4H","bars_1h":len(h1),"bars_4h":len(h4)}
    t4=[x["time"] for x in h4]
    equity=float(initial_equity); peak=equity; max_dd=0.0
    trades=[]; pos=None; skipped_leverage=0
    for i in range(40,len(h1)-1):
        bar=h1[i]
        j=bisect_right(t4,bar["time"])-1
        if j<20: continue
        c1=h1[i]["close"]; p1=h1[i-20]["close"]
        c4=h4[j]["close"]; p4=h4[j-20]["close"]
        direction="LONG" if c1>p1 and c4>p4 else "SHORT" if c1<p1 and c4<p4 else None
        # Conservative intrabar processing: stop wins if stop and target are both touched.
        if pos:
            b=h1[i]; side=pos["side"]; stop_hit=b["low"]<=pos["stop"] if side=="LONG" else b["high"]>=pos["stop"]
            tp1_hit=b["high"]>=pos["tp1"] if side=="LONG" else b["low"]<=pos["tp1"]
            tp2_hit=b["high"]>=pos["tp2"] if side=="LONG" else b["low"]<=pos["tp2"]
            if stop_hit:
                _close(pos, pos["remaining"], pos["stop"], "STOP", trades)
                pos=None
            else:
                if tp1_hit and not pos["tp1_done"]:
                    _close(pos, pos["quantity"]*0.5, pos["tp1"], "TP1", trades)
                    pos["tp1_done"]=True
                    pos["remaining"]=pos["quantity"]*0.5
                if pos and tp2_hit:
                    _close(pos,pos["remaining"],pos["tp2"],"TP2",trades); pos=None
            if trades and trades[-1].get("_equity_applied") is False:
                pass
            # Realize only when a trade is fully closed.
            if pos is None and trades and trades[-1].get("trade_id") is not None:
                last=trades[-1]
                if not last.get("equity_applied"):
                    equity += last["net_pnl_usdt"]; last["equity_applied"]=True
                    peak=max(peak,equity); max_dd=max(max_dd,(peak-equity)/peak if peak else 0)
        if pos is None and direction:
            entry=h1[i+1]["open"]
            window=h1[max(0,i-20):i]
            stop=min(x["low"] for x in window) if direction=="LONG" else max(x["high"] for x in window)
            if (direction=="LONG" and stop>=entry) or (direction=="SHORT" and stop<=entry): continue
            stop_frac=abs(entry-stop)/entry
            if stop_frac<=0: continue
            risk=equity*RISK_PCT
            notional=risk/stop_frac
            leverage=notional/equity
            if leverage>MAX_LEVERAGE:
                skipped_leverage+=1; continue
            qty=notional/entry
            r=abs(entry-stop)
            tp1=entry+r if direction=="LONG" else entry-r
            tp2=entry+2*r if direction=="LONG" else entry-2*r
            pos={"side":direction,"entry":entry*(1+SLIPPAGE_PER_SIDE if direction=="LONG" else 1-SLIPPAGE_PER_SIDE),
                 "stop":stop,"tp1":tp1,"tp2":tp2,"quantity":qty,"remaining":qty,
                 "tp1_done":False,"gross":0.0,"fees":0.0,"trade_id":len(trades)+1}
    # Mark any still-open position to last close (not counted as closed trade).
    open_position=None
    if pos:
        last=h1[-1]["close"]; sign=1 if pos["side"]=="LONG" else -1
        open_position={"side":pos["side"],"entry":pos["entry"],"mark":last,
                       "unrealized_pnl_usdt":(last-pos["entry"])*pos["remaining"]*sign}
    closed=[x for x in trades if x.get("closed")]
    wins=[x for x in closed if x["net_pnl_usdt"]>0]
    gross_profit=sum(x["net_pnl_usdt"] for x in closed if x["net_pnl_usdt"]>0)
    gross_loss=-sum(x["net_pnl_usdt"] for x in closed if x["net_pnl_usdt"]<0)
    net=sum(x["net_pnl_usdt"] for x in closed)
    pf=gross_profit/gross_loss if gross_loss>0 else (999.0 if gross_profit>0 else 0.0)
    winrate=len(wins)/len(closed) if closed else 0
    approved=(len(closed)>=30 and net>0 and pf>=1.10 and max_dd<=0.12)
    return {"ok":True,"symbol":symbol,"period":{"from":h1[0]["time"],"to":h1[-1]["time"]},
            "bars_1h":len(h1),"bars_4h":len(h4),"initial_equity_usdt":initial_equity,
            "final_equity_usdt":round(equity,6),"net_pnl_usdt":round(net,6),
            "net_return_pct":round((equity/initial_equity-1)*100,4) if initial_equity else 0,
            "closed_trades":len(closed),"wins":len(wins),"win_rate_pct":round(winrate*100,2),
            "profit_factor":round(pf,3),"max_drawdown_pct":round(max_dd*100,3),
            "skipped_leverage":skipped_leverage,"open_position":open_position,
            "fees_and_slippage":"估算：taker 0.05%/边，滑点0.02%/边；同根止损止盈同时触发时按止损优先",
            "approval_thresholds":{"min_closed_trades":30,"min_profit_factor":1.10,"net_pnl_positive":True,"max_drawdown_pct":12},
            "approved_for_paper_auto_open":approved,"trades":closed[-100:]}

def _close(pos, qty, price, reason, trades):
    sign=1 if pos["side"]=="LONG" else -1
    exit_px=price*(1-SLIPPAGE_PER_SIDE if sign==1 else 1+SLIPPAGE_PER_SIDE)
    gross=(exit_px-pos["entry"])*qty*sign
    fee=(pos["entry"]+exit_px)*qty*TAKER_FEE_PER_SIDE
    pos["gross"]+=gross; pos["fees"]+=fee
    pos["remaining"]=max(0,pos["remaining"]-qty)
    if pos["remaining"]<=1e-12:
        trades.append({"trade_id":pos["trade_id"],"side":pos["side"],"entry":pos["entry"],
                       "exit":exit_px,"exit_reason":reason,"gross_pnl_usdt":round(pos["gross"],8),
                       "fees_usdt":round(pos["fees"],8),"net_pnl_usdt":round(pos["gross"]-pos["fees"],8),
                       "closed":True,"equity_applied":False})
