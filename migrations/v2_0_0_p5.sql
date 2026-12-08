-- NEXUS QUANT v2.0.0-p5：只新增一张表，不改动旧表。服务启动时会自动执行同样的语句（CREATE TABLE IF NOT EXISTS），
-- 一般不需要手动跑；想提前在 Supabase SQL Editor 里建好也可以，重复执行无害。
CREATE TABLE IF NOT EXISTS strategy_state (
    strategy      TEXT PRIMARY KEY,   -- workbench / trend_breakout / pullback_confirm / momentum / range_reversal；'__halt__' 行存一键停开仓标志
    status        TEXT NOT NULL,      -- ACTIVE / PAUSED / LIVE_CANDIDATE（__halt__ 行为 HALTED / RUNNING）
    reason        TEXT,
    updated_at    TEXT NOT NULL,
    approved_at   TEXT,
    approved_note TEXT
);
-- 回滚：DROP TABLE strategy_state;（所有策略回到默认 ACTIVE，停开仓标志回到未停止）
