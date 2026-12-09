# NEXUS QUANT v2.0.0-p17 — OKX only / Supabase PostgreSQL persistence

## v2.0.0-p17 策略实验室扫描范围 20 → 49（基于 p16）

用户问：v2 评分表上 8 个“可开”，为什么不开单？——根因是两条线断层：
评分表（signal_scanner.scan）只是只读展示，引擎不从它开单；真正开
模拟仓的策略实验室（_lab_scan_once）默认只扫成交额最大的前 20 个币，
而 SOXL 这些币成交额刚过 2000 万门槛、排名一百多开外，实验室根本扫
不到。12:01 那轮实验室扫了 20 个币，0 个策略信号，0 开仓。

**改了什么**

- `STRATEGY_SCAN_SYMBOLS` 默认从 `20` 改成 `49`，覆盖当前全部流动性
  币池（与 v2 评分表同口径，都是 get_liquid_universe() 按成交额降序），
  让评分表上“可开”的币进入实验室视野。抽成 `_strategy_scan_limit()`
  方便测试；环境变量可覆盖，非法值回退到 49。
- 实验室仍每小时只跑一次（整点后 90 秒），仍要四个策略方向一致才给
  信号，再过风控预览（ATR 止损 ≤8%、名义 ≥5U、保证金门、6 仓上限）。
  扩大只是“有机会”，策略触发了才开，不是看到就开。

**没改的**

- 不动评分表、不动 webhook、不动交易模式、不动纸面账本、不动实盘
  持仓面板。部署后模式仍是 demo，账本不动。

## v2.0.0-p16 看板新增“实盘持仓”面板（基于 p15）

用户问：下单后这里能看到吗？——看板之前只有“模拟盘账本”面板（内部
纸面账本）。切到模拟盘/实盘后，工作台信号下的是 OKX 里的真单（模拟盘
环境或实盘环境），只记在数据库 live_positions 表里，看板上没有任何地
方显示。本版把 OKX 的实际持仓搬上看板。

**改了什么**

- 新接口 `GET /live/positions`（只读，不需要管理令牌，跟 /paper、
  /health 一样是看板读数接口）：数据库 live_positions OPEN 行 + OKX
  持仓（/api/v5/account/positions，SWAP）对账。匹配上的用数据库的入
  场/止损/TP1/TP2/开仓时间 + OKX 的现价/未实现盈亏/杠杆/保证金/强平
  价；OKX 上有、数据库没有的标 `unknown: true`（可能是用户手动开的
  仓，阶梯保护不接管）；数据库 OPEN 行在 OKX 上找不到的标 `stale: true`
  （可能已平，待同步），照常返回、不删数据库行。返回含 trade_mode、
  okx_key_set、reading_account（demo 模式读模拟盘，live/paper 模式读实
  盘）、positions、unknown_count、stale_count、okx_unavailable、
  cached、checked_at。
- OKX 读失败（code != "0" 或抛异常，或密钥未配置）时不返回 500：返回
  数据库 OPEN 行（现价用数据库 last_price/best_price，未实现盈亏
  空），okx_unavailable=true 并附 reason；OKX 读失败时 stale 保持
  False（读不到不能断定仓已平）。
- 30 秒内存缓存（仿照 _FEE_CACHE）：只缓存 OKX 读成功的那次结果，失
  败不缓存；模式切换后缓存失效（缓存里记了模式）。
- 看板：在“模拟盘账本”面板后面新增“实盘持仓”面板（LIVE POSITIONS），
  load() 里并行多拉一个 /live/positions（失败不拖垮整轮同步）；每条仓
  一行显示币种/方向/数量/入场/现价/未实现盈亏，下一行显示止损/TP1/
  TP2/杠杆/强平价/开仓时间；unknown 加“非本服务开仓，阶梯保护不接
  管”，stale 加“OKX 上无此持仓（可能已平）”，okx_unavailable 时顶部
  提示“OKX 持仓读取失败，显示数据库记录”，空仓显示“当前没有 OKX 持
  仓。”，顶部显示“当前读取：OKX 模拟盘/实盘”。
- 顺带修显示小 bug：纸面账本渲染里持仓数量写死 `/ 5`，改成 `/ 6`（p13
  起纸面上限是 6 仓）。

**没改的**

- 只读面板：不下单、不改仓、不撤单、不动阶梯、不动纸面账本、不动交易
  模式切换、不动 webhook 鉴权。
- paper 模式下读的是实盘账户的持仓，只读不交易（p15 定好的只读默认身
  份）。
- OKX 读失败时显示数据库记录并标明，不静默造数。

## v2.0.0-p15 看板三档交易模式（关/模拟盘/实盘，基于 p14）

用户说：切换实盘就下实盘了。p14 之前下单环境由 Render 变量 OKX_DEMO
决定（true=模拟盘，false=实盘），看板开关只管下不下单——开关开了也
只能下模拟单，想下真单得去 Render 改变量再重新部署。本版把环境选择
权交给看板上的三档模式切换。

**改了什么**

- 新增交易模式 `paper` | `demo` | `live`：paper 只记纸面账本不下 OKX
  单；demo 下单走 OKX 模拟盘环境 + 模拟盘密钥；live 下单走真实 OKX +
  实盘密钥。模式是下单环境的唯一控制。
- 模式跨重启持久化，照抄 halt 旗标的写法：设置文件（`trade_mode` /
  `trade_mode_prev` 字段）+ 数据库 `strategy_state` 的 `__trade_mode__` /
  `__trade_mode_prev__` 行，切模式记一条 `TRADE_MODE_CHANGED` 事件。
- 启动加载 `_load_trade_mode()`：数据库行优先，其次设置文件，两者都
  没有时按旧开关 + OKX_DEMO 迁移（开关关 → paper；开关开且
  OKX_DEMO=true → demo；开关开且 OKX_DEMO=false → live），默认 paper。
  线上当前开关是关的，部署完默认 paper，不会突然下单。
- 下单环境改走模式：`_okx_key_set()` 返回模式（demo/live，paper 返回
  live 作只读默认身份）；`_okx_creds()` 按模式取密钥（新增
  `_okx_creds_for(mode)`，demo 只认模拟盘三件套，不全返回空元组，绝不
  用实盘密钥代替，p12 严格分离规则不变）；`_okx_call` 只在 demo 模式
  加 `x-simulated-trading: 1` 头，不再读 OKX_DEMO；`_live_trading_status()`
  按模式重写门禁（paper → live_trading False、理由“纸面模式，不下单”；
  demo/live 要求对应那套密钥齐全 + DRY_RUN=false），新增 `trade_mode`
  字段，`okx_demo` 改为 mode==demo。实盘阶梯监控的门禁走同一个状态，
  paper 模式不跑，demo/live 才跑（跑在哪个环境就改哪个环境的 OCO）。
- 新接口 `POST /trade/mode`（管理令牌校验同 `/live/switch`）：body
  `{mode}`，非法 mode 返回 400；切 demo/live 要求对应那套密钥齐全
  （不全 400，点名缺哪套），并读一次 OKX 账户配置 + `_okx_perm_problem`
  权限检查（有问题 400）；切 paper 永远允许。检查期间用 `_LIVE_LOCK`
  串住 OKX 写操作，失败恢复原模式。
- `POST /live/switch` 保留兼容：enabled=false → 切 paper（并记住当前
  非 paper 模式为上次模式）；enabled=true → 恢复上次非 paper 模式，
  没有上次模式时模拟盘密钥齐全就 demo，否则 live。检查按目标模式那套
  密钥做。
- 看板：原来的实盘开关换成三档按钮（纸面 / 模拟盘 / 实盘），调
  `POST /trade/mode`；切实盘保留 confirm（“确认切到实盘？之后信号会
  用真钱自动下单。”），切模拟盘加温和 confirm，切纸面不用 confirm；
  顶部状态和“交易模式”面板按 `/health` 的 `trade_mode` 显示。

**没改的**

- halt 独立：切模式不清除 halt；`entries_halted` 仍然拦新开仓（纸面
  和实盘都拦），直到用户在看板点恢复开仓。
- p13 的 6 仓上限、p14 的保证金模式、阶梯/影线/TP1/TP2、实盘 5 仓上限、
  单笔 4% 风险、webhook 鉴权一律不动；DRY_RUN=false 仍是下单前提。
- OKX_DEMO 环境变量只决定首次默认模式；首次启动后模式以看板为准，
  改 OKX_DEMO 不再切换环境。真单只在用户在看板切到实盘后才下。

本版本基于用户上传的 `gongzuo-main 3.zip`（原始项目 v1.9.3）修改。交易市场仍仅使用 OKX USDT 线性永续合约；模拟交易账本现支持 Supabase PostgreSQL，未配置数据库时继续兼容 SQLite 本地开发。

## v2.0.0-p14 模拟盘逐仓保证金模式（基于 p13，只改模拟盘）

用户问：加保证金模式了吗？我要模拟盘无限接近实盘。p13 之前模拟盘完全
没有保证金概念：只算盈亏、不扣保证金，10U 本金能开出 1343U 名义。本版
让模拟盘按 OKX 逐仓规则走。

**改了什么**

- 开仓锁定保证金：`margin = notional / leverage`，开仓时算好记进
  preview 的 `locked_margin_usdt`，之后不变。preview 缺 notional/
  leverage 的老仓按 `entry×qty / 20` 补。
- 开仓前查可用保证金：`free = equity − Σ未平仓 locked`，equity 用
  /paper 同款定义（本金 + 已实现 + 未实现）。新仓要求
  `margin × 1.05 ≤ free`（1.05 是实盘 `execute_live_order` 同款 5%
  缓冲），不够就拒单，理由写“保证金不足（可用 X U，需约 Y U，含 5%
  缓冲）”，信号记为 rejected。检查放在 `_paper_open_from_webhook`
  里，webhook 和策略竞赛都走它，一个口子就够；p13 的 6 仓上限保留，
  两道关都过才开。
- 逐仓强平：`risk_engine.liquidation_price`（LONG `(entry×qty−margin)/
  (qty×(1−mmr))`，SHORT 镜像，MMR 默认 0.005）。引擎每周期用最新价
  或 1m 影线检查，碰到强平价就按强平价强制平仓，事件记 LIQUIDATED
  （不是 STOP_LOSS），已实现盈亏按强平价算。止损比强平价近时止损先
  触发；TP1 后已锁保证金按剩余/开仓数量等比折算，强平价与开仓时一致。
- `/paper` 和 `/risk` 新增 `used_margin_usdt` / `free_margin_usdt` /
  `margin_used_pct`（`free = max(0, equity − used)`）；看板 AI 资金
  面板加“已用保证金 / 可用保证金”两行。/risk 的保证金用 /paper
  同款权益定义，与 `state["equity"]`（风控口径，盈利不计入）不同。

**没改的**

- 实盘代码一行不动：实盘下单、live ladder、webhook 鉴权、实盘 5 仓
  上限、单笔 4% 风险一律不动。
- 模拟盘 6 仓上限保留；阶梯、影线、TP1/TP2 逻辑不动；已有 18 个仓
  一个不平——按保证金算它们已超额（总锁仓远超 10U 权益），新单要等
  它们平掉、可用保证金腾出来才开。

**注意（诚实的前提）**：v2 预览按目标杠杆定名义（名义 = 目标杠杆 ×
权益），保证金 ≈ 权益本身；权益恰好等于本金的平账上，首单也会被
1.05 缓冲拦住（10U 保证金 ×1.05=10.5 > 可用 10U）。这跟实盘一致——
实盘 avail 通常大于 AI 额度所以能开；模拟盘权益高于本金（有浮盈）
时同样能开。线上当前权益约 13.85U（已实现 +3.85U）、本金 10U，
下一单 20x（保证金 10U，需 10.5U）能开；第二单同等规模会被拒。

## v2.0.0-p13 模拟盘最多同时 6 个仓（基于 p12，只改模拟盘开仓上限）

用户问：本金只有 10U，怎么能开 18 个仓？原因是 p7 起模拟盘不设仓位上限，
每单独立按 10U 算名义、不扣已用保证金，18 个仓总名义约 1343U、总风险
敞口约 31.27U——真实账户早爆仓了。本版把模拟盘上限收回 6 个仓。

**改了什么**

- 新增常量 `MAX_PAPER_POSITIONS = 6`。`_paper_open_from_webhook` 里开仓前
  查未平模拟仓数，达到 6 个就拒单（信号记为 rejected，理由写明“已满 6/6”），
  已有仓不动。webhook 和策略竞赛都走这个函数，一个口子就够了。
- `/signals` 的 `rules` 新增 `max_paper_positions`（6），`paper_rules`
  文案改成“模拟盘最多 6 个同时持仓”；看板“模拟盘”一行同步改成
  “最多 6 个仓，杠杆不设上限”。

**没改的**

- 实盘仍是最多 5 个仓、单笔风险 4%、杠杆上限 20x，开关关着，不动。
- 模拟盘每单的杠杆/ sizing 规则不动（高分信号仍按目标杠杆开仓）；
  引擎的阶梯、影线、TP1/TP2 逻辑不动；已有 18 个仓一个不平，
  等它们自然平掉、仓数降到 6 以下后新信号才恢复开仓。

## v2.0.0-p12 模拟盘密钥与实盘密钥分开（基于 p11，只改密钥选取）

用户有 OKX 模拟盘 API，要求：实盘密钥原样保留，跑模拟（OKX 模拟盘环境）
时走模拟盘那套密钥。

**改了什么**

- 新增环境变量 `OKX_DEMO_API_KEY` / `OKX_DEMO_API_SECRET` / `OKX_DEMO_API_PASSPHRASE`。
  模拟盘只用模拟盘密钥，实盘只用实盘密钥，两套密钥绝不混用、不回退：
  `OKX_DEMO=true` 时只认模拟盘那套，模拟盘密钥没配齐服务就拒绝下单，
  绝不用实盘密钥代替；`OKX_DEMO=false` 时只认实盘那套。
- `/health` 的 live 段新增 `okx_key_set`（`demo` / `live`），只报用哪套，不报密钥值。

**没改的**

- 实盘密钥（`OKX_API_KEY` / `OKX_API_SECRET` / `OKX_API_PASSPHRASE`）原样保留，
  不读、不写、不删。
- 开仓、阶梯、监控、模拟盘规则一律不动；模拟盘账本本身不下 OKX 单，不用密钥。

**在 Render 里这样用（密钥只能由你在 Render 环境变量里填，不要发在聊天里）**

1. 加三个变量：`OKX_DEMO_API_KEY`、`OKX_DEMO_API_SECRET`、`OKX_DEMO_API_PASSPHRASE`，
   填模拟盘那套；`OKX_DEMO=true`。
2. 等重新部署后看 `/health`：`okx_demo` 为 true、`okx_key_set` 为 `demo`。
3. 再从看板打开实盘开关：下的单走 OKX 模拟盘环境（模拟资金），p11 的阶梯
   会去改模拟盘里的 OCO 止损；真钱一分不动。

**注意**：`OKX_DEMO=true` 只是换环境，不换开关逻辑。实盘开关没开时仍然只做模拟；
开了之后才下单，只不过下在模拟盘环境。

**v2.0.0-p15 起**：OKX_DEMO 只决定首次启动的默认模式（见 p15 节）；首次启动后
模式以看板三档切换为准，改 OKX_DEMO 不再切换环境。想下真单，在看板切到实盘。

## v2.0.0-p11 实盘阶梯保护（基于 p10，只动实盘监控，不改开仓）

p10 的 README 写明“实盘不受阶梯保护”，用户要求实盘也做成阶梯保护。
实盘的止损止盈是下单时挂在 OKX 的 OCO 单，本版在服务里加监控去改它们。

**改了什么**

- 新增 `live_positions` / `live_events` 表（启动时自动建表，Supabase /
  SQLite 走现有 `_paper_connect` 同一套）。实盘开仓、保护单全部挂好后
  写一条记录：币种、方向、实际均价、原始止损、TP1/TP2、成交张数、两张
  OCO 的 algoId、ladder_level、best_price、ATR、1R 距离、开仓时间。
  开仓、保护单本身（入场价、TP/SL 价位、数量、杠杆）一律不动。
- 引擎循环每 60 秒随模拟盘一起跑实盘监控 `_live_ladder_cycle()`，
  用 `_LIVE_LOCK` 串行化所有实盘 OKX 写操作（开仓、amend、紧急平仓
  共用一把锁）。监控里任何异常都只记错误返回，不把模拟盘循环或线程带死。
- 监控每轮读 OKX 持仓 + 未结 OCO，和表里 `status='OPEN'` 的记录对账。
  只管服务自己开过仓且表里有记录的仓；OKX 上有但表里没有的仓一律跳过
  并记日志，绝不动。仓已平（持仓没了或 OCO 全没了）就把记录标 CLOSED；
  OCO 全没了但持仓还在是裸仓，标 CLOSED 的同时记警告，请立刻到 OKX 手动核对。
- 对每个在管实盘仓，用同一个 `risk_engine.ladder_stop` 算新止损：浮盈
  0.5R 移保本、1R 锁 +0.5R，档位参数复用 p10 的 `LADDER_BE_R` /
  `LADDER_LOCK_R` / `LADDER_LOCK_PROFIT_R`（默认值就是 p9/p10 的
  0.5 / 1.0 / 0.5）；best 价用最新价和 p10 的 `_wick_range` 影线高低里
  更有利的那个；TP1 触发后（剩余张数减少或 OCO 少了一张）再叠加已有的
  `trail_stop`（2×ATR），止损取阶梯价和跟踪价里更有利的那个，和模拟盘
  语义一致。止损只朝有利方向动。
- 改止损只用原地修改：`POST /api/v5/trade/amend-algos`，传 algoId +
  `newSlTriggerPx`（止盈触发价不动），每张仍在的 OCO 都要改。绝不先撤
  保护单再重挂（中间裸仓不可接受）。amend 失败就保留旧止损、记错误日志、
  下轮重试；全部成功后记一条 STOP_MOVED 事件（`live_events` 表，字段含
  from / to / price / ladder_r / algoIds）。
- 新增环境变量 `LIVE_LADDER_ON`（默认 1），0 关闭实盘阶梯（模拟盘阶梯
  用 `LADDER_ON`，不受影响）。halt（停止新开仓）只拦开新单，不拦保护性
  移止损。`/health` 新增 `live_ladder` / `live_ladder_on` 字段，`/risk`
  的 limits 里也带 `live_ladder_on`。
- 重启/重部署后靠表记录 + OKX 持仓重新找回在管仓（内存字典丢了也不怕）。

**没改的**

- 开仓逻辑、入场价、TP1/TP2 价位、数量、杠杆、实盘 5 仓上限、同币去重；
  模拟盘规则、回测、策略扫描、p8 缓存。

**你必须知道的**

- **首次验证只能走 `OKX_DEMO=true` 模拟盘环境**：amend-algos 是真钱
  路径，没法离线验证。先在模拟盘环境开一单、等浮盈过 0.5R，看止损是
  不是被改到保本，再决定是否上真仓。离线测试只 mock 了 `_okx_call`，
  证明的是服务侧逻辑，不是 OKX 真实行为。
- amend 失败的兜底：保留旧止损，下轮重试；其中一张改成功、另一张失败
  时也一样（已改的那张下轮会再改到同一价，幂等），不会出现“一半新
  一半旧还以为全改了”的状态。
- 开仓成功但表写失败时，仓已在 OKX 上受保护，但监控会把它当成“表里
  没有”而跳过，永远不会被阶梯保护。`execute_live_order` 的返回值里有
  `live_position_recorded` / `live_record_error`，写失败请人工到 OKX
  核对并补记。
- 监控每轮最多 5 个实盘仓，每轮最多几十次 OKX 私有接口调用，频率不
  是问题；但每轮多 1 次 1m 影线公共行情请求（和模拟盘一样，可用
  `WICK_CHECK=false` 关掉）。
- `tests/test_v200_p11.py`（18 个测试，`_okx_call` 全部 mock）。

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

## v2.0.0-p10 阶梯增强：按最高浮盈触发 + 抓影线 + 可回测对照（基于 p9，只改模拟盘）

对 p9 阶梯的评审结论：**方向是对的**（止损只往有利方向动、TP1/TP2 不变、老仓也覆盖），
但有三个实际问题和一个没验证的假设，本版处理如下。

1. **引擎每 60 秒才取一次最新价，影线看不到。**
   价格在两次取价之间冲到 0.6R 又掉回来，p9 用“现价”算浮盈就不会保本；
   影线扫过止损，模拟盘也不会止损（实盘的止损单在交易所里，一碰就成交）。
   → 新增 `_wick_range()`：每轮读上次以来所有已收盘 1m K 线的最高/最低价。
   阶梯按“最高浮盈”触发；止损、TP1、TP2 都按影线判断；影线同时碰到止损和止盈时
   **止损优先**（顺序未知，取保守，与回测一致）；开仓那一分钟不算。
   复盘的最大浮盈/浮亏（`seen_high/seen_low`）也含影线，复盘更准。
   取不到 1m 数据就退回只看最新价（和 p9 一样）。`WICK_CHECK=false` 关闭。
   代价：每个未平仓每分钟多 1 次 OKX 公共行情请求（缓存 20 秒）；模拟盘不限仓位，
   持仓很多时每轮会慢几秒，嫌慢就关掉。
2. **被阶梯抬过的止损出场，不再记成 `STOP_LOSS`。**
   p9 里 TP1 之前被阶梯保本/锁盈打掉的单仍记 `STOP_LOSS`，复盘会把保护性出场当成
   “止损亏损”。现在止损被阶梯抬过（preview 里 `ladder_level`）的出场记 `TRAILING_STOP`。
3. **回测没有阶梯，模拟盘有。** 以前回测和模拟盘的出场规则不一致，回测结果不能用来
   判断阶梯。→ `backtest_v2.simulate` 现在调用同一个 `risk_engine.ladder_stop`
   （按本根最高/最低价触发，新止损下一根生效，止损优先）。
4. **“0.5R 保本”没有验证过，可能误伤。**
   1R = 2×ATR，0.5R 就是 1×ATR：价格涨 1 个 ATR 就把止损放到入场价，这个距离内的
   正常回踩很常见，会把本来能走到 TP1/TP2 的单在保本附近洗出去。p9 把它当成定论，
   我不能证明它对也不能证明它错，所以**把三个档位做成参数，并接进回测对照**，
   让你用历史数据自己比（见下）。默认值仍是 p9 的 0.5R / 1R / +0.5R，没有擅自改。

**新参数（环境变量，全部可选；非法值回退默认）**

| Key | 默认 | 说明 |
|---|---|---|
| `LADDER_ON` | `1` | `0` 关闭阶梯（回退到 p7 的行为：只有 TP1 后才动止损） |
| `LADDER_BE_R` | `0.5` | 浮盈到这个 R 止损移到保本 |
| `LADDER_LOCK_R` | `1.0` | 浮盈到这个 R 开始锁盈 |
| `LADDER_LOCK_PROFIT_R` | `0.5` | 锁住多少 R（自动夹到触发档的 90% 以内，防止一触发就被打掉） |
| `WICK_CHECK` | `true` | 是否抓 1m 影线 |

**怎么判断阶梯到底有没有用**：看板新增“移动止损阶梯”面板，三个按钮分别对照
“保本档提到 1.0R / 锁盈改 +0.3R / 关闭阶梯”，用 180 天历史回测（前后两半分别比，
两半都更好且后半段赚钱才算“回测支持”），结果显示在“模拟盘复盘”面板。
也可以直接 `POST /review/validate {"param":"LADDER_BE_R","suggested":1.0}`
（`LADDER_ON` / `LADDER_BE_R` / `LADDER_LOCK_R` / `LADDER_LOCK_PROFIT_R` 都支持）。
只出结果，不改任何参数；同一段历史反复试参数会越来越不可信，别试太多组。

**没改的 / 仍然存在的局限**

- **实盘不受阶梯保护**：实盘的止损止盈是下单时挂在 OKX 的 OCO 单，价位固定，
  本版没有去改交易所里的挂单（那是真钱路径，没法离线验证，不敢顺手加）。
- 1m 影线仍有缺口：同一分钟内的先后顺序看不到；两次轮询之间引擎挂掉超过 5 小时，
  更早的 1m 数据取不到（单次最多取 300 根）。
- TP1（1R 平半仓）、TP2（2R~3R）价格与触发逻辑不变；开仓规则、策略扫描、p8 缓存不变。
- 阶梯让“浮盈回吐”变少，但一定会增加“保本附近被洗出去”的单，总体是赚是亏要看回测对照
  和后续模拟盘样本，不要仅凭昨晚一次回撤下结论。
- `tests/test_v200_p10.py`（20 个测试，含两个变异检查：关掉影线 / 阶梯忽略最高价，
  对应用例都会失败）；p9 里“昨晚复盘”用例的出场名随第 2 条改为 `TRAILING_STOP`。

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
| `STRATEGY_SCAN_SYMBOLS` | `49` | 每次扫描的币数（按成交额从高到低；默认覆盖当前全部流动性币池；实验室每小时只跑一次，49 个币对 512MB 实例没压力） |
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
