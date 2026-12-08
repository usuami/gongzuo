# NEXUS QUANT v2.0.0-p9 — OKX only / Supabase PostgreSQL persistence

本版本基于用户上传的 `gongzuo-main 3.zip`（原始项目 v1.9.3）修改。交易市场仍仅使用 OKX USDT 线性永续合约；模拟交易账本现支持 Supabase PostgreSQL，未配置数据库时继续兼容 SQLite 本地开发。

## v2.0.0-p8 读接口快照缓存 + /paper 瘦身（基于 p7）

只让“看”的变快，不改任何交易行为。线上实测：`GET /signals` 一次
16.7 秒（每次现场重算 OKX K 线 + 解析 Telegram），`GET /paper`
3.6 秒且返回 162KB；看板每 60 秒自动刷一次，刷新要等 7 秒以上。

- **快照缓存**：`GET /signals` 和 `GET /paper` 60 秒内直接返回快照
  （`cached: true` + `cache_age_seconds` 标明），过期现场重算。快照
  最长只信 180 秒（TTL 60 秒 < 180 秒，过期数据永远不会被返回）。
  现场重算失败时不返回旧数据（`/signals` 的失败写进返回体，
  `/paper` 走原来的 error 返回体）。
- **交易行为完全不变**：纸面引擎每 60 秒那轮、webhook、策略扫描、
  风险引擎、实盘开关都不动；开仓平仓仍用现场算的新鲜数据。
- **/paper 瘦身**：实测 162KB 里，未平仓 19.5KB、已平仓 65.8KB、
  signals 19.8KB、events 28.8KB。看板每仓只用 preview 里的 4 个字段
  （notional_usdt / leverage / tp1_quantity / tp2_quantity），其余
  35 个字段从不显示；signals 的完整 payload、events 里几 KB 的回测
  报告明细也没有任何界面在用。瘦身后 preview 只留 4 个键、signals
  去掉 payload、超过 1KB 的 event 明细只留摘要；顶层字段不变，
  看板显示和原来一模一样。
- **流量与耗时**（本地 TestClient、真实网络、与改动前同一批种子数据）：
  `GET /signals` 首次 6.28 秒、第二次（60 秒内）0.004 秒，内容一致
  （unified / eligible_to_open 相同）；`GET /paper` 48,504 字节（改动前
  122,940 字节，线上曾测 162KB），第二次 0.003 秒。看板一次刷新的
  总下行约 250KB → 约 130KB（`/` 与 `/signals/v2` 未动）。
- **`/health` 也缓存**：线上一次曾测 2.2 秒，慢在每次对 Supabase 做
  `SELECT 1`（`_paper_db_connected`），其余全是环境变量和内存读数。
  同款快照缓存，TTL 60 秒、最长只信 90 秒，字段结构不变，只多
  `cached` / `cache_age_seconds` 两个标记。TTL 取 60 而不是 30：
  缓存时间戳在现场算完（约 2.2 秒）才打，看板主刷新每 60 秒拉一次，
  到达时快照年龄约 58 秒，TTL 30 会每次都重算，等于没缓存；60 秒
  正好让主刷新 3 次里命中 2 次，且数据最多旧 60 秒，仍在 90 秒上限内。
  本地 TestClient 实测（mock 0.5 秒数据库延迟模拟 Supabase 往返）：
  首次 0.505 秒、60 秒内第二次 0.0034 秒。线上首次约 2.2 秒，
  命中缓存后只剩毫秒级。
- **持仓分隔线移到 header 上边**：原来每仓的横杠画在 header 行和
  现价行之间，现价止损看着像下一个币的，老看错。改成 header 行顶
  部画线（`poshead`：顶线、无底线），第一个持仓的顶线就是“当前模
  拟持仓数量”行自带的底线（`posfirst`：只去底线，不另加顶线，避
  免两条线叠成 2px）。“header + 现价 + 止损”成一个视觉整体；
  文字、数字、字段一个没动。`tests/test_v200_p8.py` 里有顺序断言
  锁住这个改法。

## v2.0.0-p9 浮盈保护阶梯（基于 p8，只改模拟盘）

背景：2026-12-08 夜里模拟账本权益从约 35 USDT 跌回约 14 USDT。
p7 的止损只在 TP1 触发后才动（移到保本），且只对 risk_model=="v2"
的仓；TP1 之前止损完全不动，浮盈到了 0.5R、1R 但没到 TP1（2R~3R
才到 TP2），价格一回头就全吐回去；v1.9.5 时开的 5 个老空单连 TP1
后的跟踪都没有。用户点名这是当前最大的问题。

- **阶梯**：每轮引擎循环对每一个未平模拟仓都跑，不论 tp1_done、
  不论有没有 risk_model。1R = 开仓止损距离，浮盈 f = 浮盈 / 1R：
  f ≥ 0.5 时止损移到保本（含成本）；f ≥ 1.0 时止损移到锁定 +0.5R
  （LONG 为入场 + 0.5R，SHORT 为入场 − 0.5R，不低于保本价）；TP1
  触发后已有的 2×ATR 跟踪继续跑，止损取阶梯价和跟踪价里更有利的
  那个（LONG 取大，SHORT 取小）。止损只朝有利方向移动，绝不往
  不利方向挪。
- **1R 的存取**：新开仓把 1R 写进 preview_json（v2 路径写
  `r_distance` = ATR 止损距离；`_paper_open_from_webhook` 里没有
  的按 |entry − stop| 补，v1 摆动止损距离即 1R）。已有仓按这个
  顺序取 R：preview 里已存的 1R > atr 存在时用 atr_stop_mult × atr
  > 都没有时用 |entry − 当前止损|（老仓止损从没动过，当前止损就
  是原始止损）。第一次循环缺 1R 就补写进去，之后止损移动不再影
  响 R。
- **事件**：止损移动继续用现有的 STOP_MOVED 事件，detail 里注明
  触发档位（`ladder_r` 0.5 或 1.0）；只有跟踪动了时不带该字段。
- **浮点容差**：阈值带 1e-9 容差。TP1 价 − 入场价的浮点结果可能
  比存的 R 小约 1e-15，不加容差会在恰好 1R 处掉进 0.5 档（v1.9.3
  修 RR 的同类问题：`1.9999999999999998`）。
- **没改的**：TP1（1R 平半仓）、TP2（2R~3R）价格与触发逻辑；开仓
  规则与评分；实盘路径（只走原逻辑，不读阶梯）；回测；策略扫描；
  p8 的缓存与瘦身。`tests/test_v200_p9.py` 有 18 个测试覆盖阶梯
  各档、老仓、跟踪取优、TP1/TP2 不变和昨晚复盘。

## v2.0.0-p7 模拟盘不设仓位/杠杆上限（基于 p6）

用户要求：模拟不限制仓位和杠杆，看准了直接上 20 倍；切换到实盘还是
5 个仓位、20 倍杠杆上限。

- **模拟盘（纸面）**：不再限制同时持仓数（同币仍不重复开仓）、不再
  有杠杆上限，组合总风险/同方向风险/当日亏损/总回撤停止线也不再拦
  模拟开仓。评分 ≥80 的信号目标杠杆 20x、70~80 分目标 10x、低于
  70 分仍按风险预算（4% × 评分/波动/回撤/连亏系数）算仓。策略扫描
  的信号按固定分 70 分，目标 10x。
- **单笔风险**：目标杠杆下的单笔风险 = 目标杠杆 × 止损距离。例如
  20x 配 1% 止损，一笔亏掉本金的 20%；配 0.5% 止损亏 10%，配 2%
  止损亏 40%。模拟会更快见分晓：激进 sizing 到底是赚钱还是爆仓。
- **实盘**：完全不变——最多 5 个持仓、杠杆上限 20x、单笔风险本金
  4%、组合限制全部保留。阶段 2（ATR 止损 + 动态仓位）本来就只作用
  于模拟盘，实盘走原来的摆动止损逻辑。
- **回测**：跟模拟盘一致，同样不设上限、同样按评分目标杠杆 sizing，
  否则回测结果和模拟盘行为对不上。
- **看板**：“AI 可用资金”面板的三行（4%/20x/5 个）现在标明是实盘
  规则，另加一行“模拟盘：仓位/杠杆不设上限”。`GET /signals` 的
  `rules` 里也分开写了 `paper_rules` 和 `live_rules`。
- 5 USDT 模拟盘（另一个独立模拟）不受影响，仍是 1 个仓、单笔风险 1%。

## v2.0.0-p6 修正（基于 p5）

p5 的两个不完善之处，已在本版修复：

1. **震荡反转几乎不触发**：`strategies.range_reversal` 原来要求 1h 价格突破 20 根均值 ±2σ 且 RSI <30/>70 且当根反向收线。三个条件本身反相关（RSI 极端时当根 K 线通常是同向收线），合成数据上每 2000 根 K 线只触发 0~1 次，策略永远攒不够晋级所需的 100 笔样本。改为 1.5σ + RSI 35/65 后，触发率约 0.6%/根，与趋势突破（约 0.6~0.8%/根）同量级；策略形态（震荡市 + 触带 + 超买超卖 + 反向收线）没变。
2. **形状测试空转**：`test_build_signals_shape_and_no_lookahead_keys` 原来只断言触发最多的 momentum / pullback_confirm > 0，trend_breakout 和 range_reversal 即使 0 次也会通过；`test_run_reports_verdict_per_strategy` 只断言四个策略成交总数 > 0，单个策略 0 成交也能通过。现改为四个策略逐个断言（信号数 > 0、回测样本内/样本外各自成交 > 0）。新增 `tests/test_v200_p6.py` 把触发率分布钉死在固定种子数据上。

数据库迁移无变化（仍是 `migrations/v2_0_0_p5.sql` 那一张 `strategy_state` 表）。

## v2.0 开发进度（按六阶段推进，每阶段测试通过后再进入下一阶段）

| 阶段 | 内容 | 状态 |
|---|---|---|
| 1 | 信号引擎升级：多指标评分、趋势过滤、成交量、OI、资金费率、BTC 联动 | 完成 |
| 2 | 风险管理升级：动态仓位、组合风险限制、ATR 止损、动态止盈 | 完成（仅模拟盘） |
| 3 | 回测系统升级：历史回测、手续费与滑点、样本外验证 | **工具完成，待用真实数据跑** |
| 4 | AI 复盘训练：记录错误、识别策略弱点、提出改进参数 | 完成 |
| 5 | 模拟盘验证：四个策略竞争、自动淘汰 | **本版完成代码；需要你在 Render 上连续跑出样本** |
| 6 | 策略晋级 + 实盘安全：门槛、人工批准、停开仓、紧急平仓 | **本版完成代码；门槛要靠模拟盘样本才能通过** |

### 阶段 1 改了什么

- 新增 `signal_engine.py`（纯计算）：满分 100 = 趋势 25 + 动量 20 + 成交量 15 + OI 15 + 资金费率 10 + BTC 联动 15。
- 硬性拦截（不看分数）：1h/4h 不同向、4h 收盘在 EMA50 逆势一侧、RSI 过热追单、资金费率极端拥挤、1h 波动过低、做多时 BTC 不配合（沿用 v1.9.5 老规则）。
- OI 或资金费率取不到时**不补假数据**：按可用维度归一化，并标 `data_complete=false`。
- 币池：OKX 在线 USDT 线性永续中，24h 成交额 ≥ `LIQ_MIN_24H_USDT`（默认 2000 万 USDT）且买卖价差 ≤ `LIQ_MAX_SPREAD_BPS`（默认 8bps）的全部币种。
- 新接口（只读）：`GET /signals/v2`（扫描，缓存 120 秒；`?refresh=true` 强制刷新）、`GET /signals/score?symbol=XXXUSDT`（单币明细）。
- webhook：原有校验全部保留，之后多一道 v2 门槛（流动性 + 评分方向一致 + 无硬性拦截 + 分数 ≥ `SIGNAL_MIN_SCORE`）。通过的信号把评分与各维度明细写进 `paper_signals.payload_json`；被门槛拒绝的写一条 `paper_events`（`SIGNAL_GATE_REJECTED`），**不改表结构**，原有数据库数据不受影响。
- 看板新增“信号评分 v2”面板；原有面板与风控数字不变。

### 阶段 1 新增环境变量（全部可选）

| Key | 默认 | 说明 |
|---|---|---|
| `SIGNAL_V2_GATE` | `true` | 设 `false` 立即退回 v1.9.5 的 webhook 行为（回滚开关） |
| `SIGNAL_MIN_SCORE` | `60` | v2 开仓最低评分 |
| `SIGNAL_MIN_ATR_PCT` | `0.15` | 1h ATR 占价格百分比下限 |
| `SIGNAL_FUNDING_BLOCK` | `0.001` | 资金费率拥挤拦截线（每 8h） |
| `LIQ_MIN_24H_USDT` | `20000000` | 流动性：24h 名义成交额下限 |
| `LIQ_MAX_SPREAD_BPS` | `8` | 流动性：买卖价差上限 |
| `SCAN_MAX_SYMBOLS` | `40` | 每次扫描评分的币数（按成交额从高到低） |
| `SCAN_WORKERS` | `4` | 扫描并发数（OKX 公共接口有限速，不建议调高） |
| `SCAN_CACHE_SECONDS` | `120` | 扫描结果缓存时间 |

### 阶段 2 改了什么（仅模拟盘；实盘价位、仓位、下单路径不变）

- 新增 `risk_engine.py`（纯计算）。
- ATR 止损：1h ATR(14) × 2，最小 0.4%，超过 8% 拒绝；取代模拟盘原来的摆动高低点止损。
- 动态仓位：实盘以 4% 为上限，按评分（≥80 全额 / 70–80 ×0.75 / 其余 ×0.5）、波动、回撤、连亏缩小；手续费和滑点估计计入单笔亏损预算。模拟盘 v2.0.0-p7 起：评分 ≥80 目标杠杆 20x、70~80 目标 10x、低于 70 分仍按风险预算算仓。
- 组合限制（实盘）：总在险 12%、同方向 8%、当日亏损 8%（UTC 日）、回撤 10% 减半 / 20% 停止开仓、组合名义价值 ≤ 权益 20 倍。模拟盘 v2.0.0-p7 起不设这些限制。
- 动态止盈：TP1=1R 平半仓 → 止损移到保本 → 按 2×ATR 跟踪；TP2 按评分取 2R / 2.5R / 3R。
- 模拟引擎改用 OKX 最新成交价（原为上一根 1h 收盘价）；价格越过止损时按更差的实际价成交。
- 新接口 `GET /risk`，看板新增“组合风险”面板。拒绝记录为 `paper_events` 的 `RISK_REJECTED`。不改表结构；升级前已开的仓按旧规则管理。
- 注意：v1.9.3 曾移除 12% 组合上限，本阶段在实盘重新启用；模拟盘 v2.0.0-p7 起不再设组合上限。

| Key | 默认 | 说明 |
|---|---|---|
| `RISK_V2` | `true` | 设 `false` 退回阶段 1 的价位与仓位（引擎仍用最新成交价） |
| `ATR_STOP_MULT` / `TRAIL_ATR_MULT` | `2` / `2` | 止损 / 跟踪的 ATR 倍数 |
| `MIN_STOP_PCT` / `MAX_STOP_PCT` | `0.4` / `8` | 止损距离范围（%） |
| `PORTFOLIO_MAX_RISK_PCT` / `SAME_SIDE_MAX_RISK_PCT` | `12` / `8` | 总 / 同方向在险上限（%） |
| `DAILY_MAX_LOSS_PCT` | `8` | 当日亏损停开线（占 AI 资金 %） |
| `DRAWDOWN_REDUCE_PCT` / `DRAWDOWN_HALT_PCT` | `10` / `20` | 回撤减半 / 停开 |
| `SLIPPAGE_PER_SIDE` | `0.0002` | 单边滑点估计 |

已知限制：引擎按间隔取价，两次之间的插针看不到；模拟账本成交价本身不另扣滑点；`backtest.py` 尚未使用这套规则（阶段 3）。

### 阶段 3 改了什么

- 新增 `backtest_v2.py`：组合级回测，直接复用模拟盘的评分与风控；下一根开盘成交，只用已收盘数据。
- 成本：手续费 0.05%/边、滑点 0.02%/边、资金费（缺历史的时段按每 8h 0.01% 扣）。
- 样本外验证：前 70% 在 9 组参数（最低评分 60/70/80 × ATR 1.5/2/2.5）里调参，后 30% 验证；当前参数单独报告。
- 通过标准（看样本外）：≥30 笔、净利为正、盈亏因子 ≥1.10、最大回撤 ≤12%。结论只做展示，不自动改参数、不开实盘。
- 用法：看板“历史回测”填管理令牌后点运行；或 `python backtest_v2.py --days 180 --capital 15`。接口 `POST /backtest/run`、`GET /backtest/report`。
- 旧 `backtest.py` 保留但不要用于判断：它会读到当时尚未收盘的 4h K 线，结果偏乐观。
- 局限见报告里的 `limitations`。

### 阶段 4 改了什么

- 新增 `review_engine.py`：规则 + 统计复盘（不是大模型，不会自动训练或改参数）。
- 记录：模拟引擎记下持仓期间见过的最高/最低价；开仓时记下当时参数。亏损单打标签（开仓即走反、浮盈回吐、两小时内止损、成本吃掉利润）。
- 弱点：按方向、币种、评分档、弱项维度分组；分组少于 8 笔不下结论。
- 建议：已平仓满 20 笔才给，只涉及 `SIGNAL_MIN_SCORE`、`ATR_STOP_MULT`、`TRAIL_ATR_MULT`。
- 验证：看板点“回测对照”，180 天分两半，两半都更好且后半段赚钱才算支持。通过后由你手动在 Render 改环境变量。
- 接口 `GET /review`、`POST /review/validate`（需管理令牌）。只统计模拟盘；升级前开的仓没有最高/最低价记录。

### 阶段 5/6 改了什么（策略竞争 · 自动淘汰 · 晋级 · 实盘安全）

**先说清楚三件事**

- 四个策略（趋势突破 / 回踩确认 / 动量 / 震荡反转）是常见的教科书写法，**阈值没有调过、没有在真实行情上验证过**。有没有用，只能看回测 + 模拟盘样本。离线测试用的是合成数据，里面的盈亏数字不是证据。
- 晋级门槛（≥100 笔、扣费扣滑点后 PF ≥ 1.30、最大回撤 ≤ 12%、样本外通过、人工批准）是**最低验收线，不是盈利保证**。100 笔的统计置信度其实有限，面板会同时显示“平均 R 的 95% 下界”供参考。四个策略同时竞争，总会有一两个“看起来不错”的，这是挑选偏差。
- **策略竞争本身永远只开模拟仓。** `LIVE_CANDIDATE` 只是候选名单，不会自己下实盘单；实盘开关仍然是你人工在面板里开。

**新增模块（纯计算的都不联网、不下单、不写库）**

- `strategies.py`：四个策略的进场规则，只看已收盘 K 线。同一个币两个策略给出相反方向 → 全部丢弃。仓位、止损、止盈统一走 `risk_engine`（ATR 止损、动态仓位、组合限制），策略之间只差“什么时候进场”。策略没有评分，模拟盘和回测统一按 70 分（目标杠杆 10x、TP2=2.5R）处理，两边口径一致。
- `strategy_lab.py`：按策略统计（PF、回撤、连亏、平均 R）、自动淘汰规则、晋级门槛逐项核对。
- `strategy_backtest.py`：四个策略各自的历史回测 + 样本外验证，复用阶段 3 的撮合与成本，通过标准沿用 `backtest_v2.verdict`（≥30 笔、净利为正、PF ≥ 1.10、回撤 ≤ 12%）。
- `main.py`：策略扫描线程（每根 1h K 线收盘后 90 秒扫一次，默认前 20 个流动性币）、统计与状态接口、停开仓与紧急平仓。
- 数据库：新增 `strategy_state` 一张表（启动时自动创建，旧表不动）。信号记录的 JSON 里多一个 `strategy` 字段；升级前和本地工作台推送的信号一律算 `workbench`。

**自动淘汰**：任一条成立就暂停（不再开新仓，已有持仓照常管理）——连续亏损 ≥ 6 笔；最近 20 笔 PF < 0.8；回撤 > 12%。暂停后**只能人工恢复**，恢复后只统计恢复之后的新交易，避免马上又被旧的连亏再次暂停。已批准的候选一旦触发，会被降为暂停并撤销资格。

**多个策略抢仓位**：四个策略和工作台共用同一个模拟账本（模拟盘 v2.0.0-p7 起不设仓位上限）。已平仓笔数少的策略优先拿仓位，让样本少的策略也能积累样本。

**成本口径**：策略统计的盈亏因子扣了手续费，**并额外扣了估计滑点**（`SLIPPAGE_PER_SIDE`，默认单边 0.02%），因为模拟成交价本身不含滑点。

**实盘安全（逐项）**

| 项目 | 现状 |
|---|---|
| 模拟盘与实盘账本分离 | 本来就是分开的：模拟盘读写 `paper_*` 表；实盘走 OKX 账户。策略统计只统计模拟盘 |
| 默认模拟盘 | **已修正**：未设置 `DRY_RUN` 时按 `true` 处理（以前代码按 `false`，与文档不符）。要实盘必须显式设 `DRY_RUN=false` |
| 实盘需要人工开启 | 不变：管理令牌 + `/live/switch` |
| API Key 不允许提现权限 | **新增**：开启实盘时、每次实盘下单前都读 OKX 账户配置的 `perm`；含 `withdraw` 或读不到 `perm` 一律拒绝 |
| 实盘必须通过独立风控 | **新增**：实盘只接受“已人工批准的实盘候选”策略（当前实盘信号来源是 `workbench`）；`LIVE_REQUIRE_APPROVED=false` 可关闭，不建议 |
| 数据库/行情异常禁止新开仓 | **新增**：每次新开仓前检查数据库连通和 OKX 行情；异常就拒绝（工作台信号、策略竞争、实盘都生效） |
| 一键停止新开仓 | **新增**：`POST /halt`；同时写设置文件和数据库，重启后仍生效 |
| 紧急平仓 | **新增**：`POST /emergency/close`（`confirm=true`，`scope=paper` 或 `all`）。先停开仓，再平模拟仓；`all` 还会市价平掉 OKX 全部永续持仓并撤掉未触发的保护单。不看 `LIVE_TRADING` / `DRY_RUN`（关掉实盘之后也要能平遗留仓位）。**这段只做过离线单测，没有对真实 OKX 联调；第一次请先在 `OKX_DEMO=true` 的模拟盘环境试** |

**新接口**

| 接口 | 说明 |
|---|---|
| `GET /strategies` | 策略榜：状态、统计、晋级门槛逐项结果（只读） |
| `POST /strategies/backtest` | 后台跑四个策略的回测（管理令牌；与其它回测互斥，最多 5 个币、60~365 天） |
| `POST /strategies/action` | `{"strategy","action"}`：`approve` / `pause` / `resume` / `revoke`（管理令牌）。`approve` 服务端会重新核对全部门槛，不满足返回 409 |
| `GET /safety` | 停开仓状态、当前是否被拦截及原因、实盘状态 |
| `POST /halt` | `{"halted": true/false}`（管理令牌） |
| `POST /emergency/close` | 见上（管理令牌） |

**新增环境变量（全部可选）**

| Key | 默认 | 说明 |
|---|---|---|
| `STRATEGY_LAB` | `true` | 设 `false` 关闭策略扫描（不再自动开策略模拟仓；淘汰与统计照常） |
| `STRATEGY_SCAN_SYMBOLS` | `20` | 每次扫描的币数（按成交额从高到低；512MB 实例不建议调大） |
| `PROMOTE_MIN_TRADES` / `PROMOTE_MIN_PF` / `PROMOTE_MAX_DD_PCT` | `100` / `1.30` / `12` | 晋级门槛 |
| `PAUSE_LOSS_STREAK` / `PAUSE_WINDOW` / `PAUSE_WINDOW_PF` / `PAUSE_MAX_DD_PCT` | `6` / `20` / `0.8` / `12` | 自动淘汰规则 |
| `LIVE_REQUIRE_APPROVED` | `true` | 实盘只接受已批准的候选策略 |

**升级前请注意（会改变现有行为的三处）**

1. 如果你现在已经开着实盘：升级后实盘信号会被拒绝，直到 `workbench` 满足门槛并被你批准（或你设 `LIVE_REQUIRE_APPROVED=false`）。
2. 如果你没设 `DRY_RUN` 而 `LIVE_TRADING` 是开的：升级后按“只演练”处理，不再真发单；要实盘请显式设 `DRY_RUN=false`。
3. 策略扫描会在模拟账本里多开仓位，占用共同的 5 个仓位；不想要就设 `STRATEGY_LAB=false`。

**使用顺序**：部署 → 看板“策略竞争”点“运行策略回测” → 让模拟盘连续跑 → 每个策略积累到足够样本后再看门槛 → 满足才会出现“批准为实盘候选”按钮。回滚：`STRATEGY_LAB=false` + `LIVE_REQUIRE_APPROVED=false` 即回到阶段 4 的行为（`DRY_RUN` 默认值的修正不回滚）。数据库迁移脚本见 `migrations/v2_0_0_p5.sql`（启动时会自动执行同样的语句，一般不用手动跑）。

### 实盘与模拟的分离（保持不变）

`LIVE_TRADING` 默认关闭、`DRY_RUN` 默认 true；开启实盘必须同时满足：管理令牌人工切换、`DRY_RUN=false`、OKX 三项 API 凭据齐全。阶段 1～4 没有改动任何下单路径；阶段 5/6 只给实盘路径加了拒绝条件（权限检查、候选批准、停开仓），并新增“只平仓”的紧急平仓。

**注意**：阶段 5/6 起未设置 `DRY_RUN` 时按 `true` 处理，与“默认 true”一致；仍建议在 Render 显式设置 `DRY_RUN=true`。

## 数据持久化（v1.9.4 起）

Render 免费实例没有持久磁盘。配置 `DATABASE_URL` 后，模拟账本会直接写入 Supabase PostgreSQL，不再依赖 Render 的 `/tmp`。启动时自动创建以下三张表：

- `paper_signals`：已接收/拒绝/实盘结果的信号记录
- `paper_positions`：模拟持仓、数量、止损止盈、已实现盈亏与手续费
- `paper_events`：开仓、止盈、止损、平仓等事件流水

Render 环境变量：

| Key | Value |
|---|---|
| `DATABASE_URL` | Supabase **Session pooler** URI（完整连接串，密码仅在 Render 保存） |

连接串示例格式：

```text
postgresql://postgres.<project-ref>:<URL-encoded-password>@aws-0-<region>.pooler.supabase.com:5432/postgres
```

使用 Session pooler；URI 的用户名应以 Supabase 页面给出的值为准。密码含 `@`、`#`、`/`、`%` 等字符时先做 URL 百分号编码。不要把连接串提交到 GitHub、README、源代码或聊天。

当 `DATABASE_URL` 存在时，应用使用 PostgreSQL 并启用 SSL；连接失败时不会静默退回 SQLite，以免用户误以为数据已持久化。`/health` 返回 `paper_db_backend=postgresql` 和 `paper_db_persistent=true`，且 `paper_db_connected=true` 才表示当前数据库连接测试通过。没有设置 `DATABASE_URL` 时使用 `PAPER_DB_PATH` 指向的 SQLite 文件（默认 `/tmp/paper-trading.sqlite3`，Render 免费实例重启后仍可能丢失）。

## 旧 SQLite 数据

本次改造不会自动导入旧 SQLite 文件。若旧账本仍有需要保留的数据，必须先取得旧 SQLite 数据库文件，再单独执行迁移；如果旧文件已因 Render 临时磁盘重启/重新部署而丢失，无法从新数据库恢复。

## 风控与实盘

保留原项目风控与实盘开关逻辑：单笔风险预算 4%、杠杆上限 20x、最多 5 个同时持仓；`LIVE_TRADING` 默认关闭，`DRY_RUN` 默认 true。数据库迁移不代表开启实盘。建议先使用模拟盘和模拟交易模式验证。

## 部署

Render Build Command 使用默认 Python 安装依赖即可；`requirements.txt` 已增加 `psycopg2-binary`。设置 `DATABASE_URL` 后重新部署。部署后检查：

- `GET /health`：`paper_db_backend` 应为 `postgresql`，`paper_db_persistent` 应为 `true`，`paper_db_connected` 应为 `true`
- `GET /paper`：确认模拟账本可以读取

## 本地检查

```bash
python -m py_compile main.py market_router.py worker.py
python -m unittest discover -s tests -p 'test_v200_p5.py' -v         # 需要已安装 fastapi
python -m unittest discover -s tests -p 'test_v200_p4.py' -v         # 需要已安装 fastapi
python -m unittest discover -s tests -p 'test_v200_p3.py' -v         # 需要已安装 fastapi
python -m unittest discover -s tests -p 'test_v200_p2.py' -v         # 需要已安装 fastapi
python -m unittest discover -s tests -p 'test_v181.py' -v
python -m unittest discover -s tests -p 'test_v193.py' -v
python -m unittest discover -s tests -p 'test_v200_p1.py' -v
python -m unittest discover -s tests -p 'test_v200_p1_webhook.py' -v   # 需要已安装 fastapi
```
