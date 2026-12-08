# v1.9.2 平衡策略模拟版变更

- 单笔止损风险预算：权益的 4%。
- 杠杆上限：20x（仅作为名义仓位上限，不会主动放大风险）。
- 最大同时持仓：5 个；同一币种不重复开仓。
- 平衡组合风控：所有未平仓初始止损风险合计不超过权益的 12%。
- 入场过滤：1H/4H 趋势同向、RR 至少 1:2；做多需 BTC 趋势配合。
- 止盈：TP1 触及 1R 平 50%，TP2 触及 2R 平剩余 50%；止损优先处理同一根 K 线内的冲突触发。
- 回测：`POST /backtest/run`，请求体 `{"symbol":"BTCUSDT"}`；服务读取 OKX 最近最多 300 根已收盘 1H 和 4H K 线，计入估算 taker 手续费 0.05%/边与滑点 0.02%/边。
- 自动模拟开仓默认关闭。需回测达到至少 30 笔已平仓、净收益为正、Profit Factor >= 1.10、最大回撤 <= 12%，并人工检查报告后，才手动设置 `PAPER_BACKTEST_APPROVED=true` 和 `PAPER_AUTO_OPEN_ENABLED=true`。
- 实盘交易硬锁：任何环境变量或 API Key 都不能解锁实盘。

重要：免费 Render 的 `/tmp` SQLite 不持久，重启或重新部署可能清空模拟账本。

---

# render-signal-service — 两路信号统一服务（512 MB Render 版）

只做信号统一和模拟记录，**默认不下真单、不连钱包、不花真钱**。纯 Python，无 Node、无本地服务、无子进程，Render 512 MB 单实例可正常运行。

当前版本：**v1.9.1**。只使用 OKX 在线 USDT 线性永续合约作为动态币池和 K 线来源；不请求 Binance 行情、不提供 Binance 账户/手续费入口。**本版本只做模拟交易，真实下单路径已硬锁。****v1.5.0 新增本地 Trend Workbench 直推 Webhook**，v1.6.0 改进推送可靠性，v1.7.0 新增 SOL/XRP/DOGE 纸面演练：`POST /webhook/signal`，本地工作台出信号直接推给 Render，不经 Telegram 中转下单；认证用 `SIGNAL_WEBHOOK_SECRET`，默认纸面模式。

## Meme 那路为什么去掉了

v1.4.0 把 MemeRadar / AVE BSC 热榜那路整个移除了：不拉 AVE 热榜、不解析 Meme 候选、`/signals` 里不再有 `meme_radar`、`meme_qualified`，也不再需要 `AVE_API_KEY` 环境变量。原因很直接：**这些 BSC Meme 币不在币安合约上线，币安上下不了单**，拉了信号也开不了实盘单，只剩 BTCUSDT、ETHUSDT 这两个能下单的币。所以服务在 v1.7.0 之前只做 BTC/ETH 趋势 + TG 过滤/共振；v1.7.0 起白名单多了 SOLUSDT、XRPUSDT、DOGEUSDT，同样只走趋势 + TG 两路。

## 512 MB 版改了什么

上一版在本地跑，要启动 Node 的 Trend Workbench 服务查 K 线，Render 上没有这个东西，Node 也太重，放不进 512 MB。这一版全部改成 Python 直调公开 HTTP 接口：

| 原来 | 512 MB 版 |
|---|---|
| 本地 Node 启动 Trend Workbench 查 K 线 | 优先级：币安 `GET https://api.binance.com/api/v3/klines?symbol=BTCUSDT&interval=1h&limit=100`（主）→ 币安 vision `GET https://data-api.binance.vision/api/v3/klines`（备）→ OKX 公开 K 线 `GET https://www.okx.com/api/v5/market/candles?instId=BTC-USDT&bar=1H&limit=100`（同理 4H、ETH-USDT）→ Kraken 公开 OHLC `GET https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=60`（同理 240、ETHUSD），均无需 Key；按顺序逐个尝试，第一个成功即用 |
| Telegram 频道信号 | 直调公开网页 `https://t.me/s/binanceai888`，无需登录、无需 Bot API、无需 token，只做过滤/否决和共振 |

`requirements.txt` 只有三行：`fastapi`、`uvicorn`、`requests`。没有大包、没有后台线程、没有大内存缓存，每次请求现拉现算、用完即丢，单 worker 运行。

## 它统一了哪两路信号

1. **BTC / ETH 趋势：币安公开 K 线（主）> OKX 公开 K 线 > Kraken 公开 OHLC（备，替代 Trend Workbench）**
   BTC 配合 = 1 小时最近收盘价高于 20 根前收盘价，且 4 小时最近收盘价不低于 20 根前收盘价；
   否则 BTC 不配合，新单不开。两个收盘价都写在 `/signals` 返回的 `trend.btc.h1` / `h4` 里。
   优先级 v1.3.2：1) `api.binance.com`，2) `data-api.binance.vision`，3) OKX，4) Kraken，
   按顺序逐个尝试，第一个成功即用，实际用的是哪一路写在 `/signals` 返回的 `trend.endpoint_used` 里。
   币安放第一是因为下单在币安，价格与币安一致；OKX/Kraken 只是币安在 Render 上
   被地区限制时的兜底：`api.binance.com` 在 Render 上常返回 451 地区限制，
   `data-api.binance.vision` 在 2026-12-07 线上实测返回 418 I'm a teapot，两路都可能被挡，
   挡住时自动往后走 OKX/Kraken，不会让 BTC 趋势直接变未知。
   OKX 返回最新在前、Kraken 返回已按时间正序、币安返回已按时间正序，代码统一按时间正序取收盘价，配合规则不变。
   请求失败时跳过这步、记入 `errors`，此时 BTC 趋势未知，新单按保守规则不开。
2. **Telegram 频道：四哥AI监控（@binanceai888，公开频道）**
   直调公开网页 `https://t.me/s/binanceai888`，无需登录、无需 Bot API、无需 token。
   每次取最近 20 条信号帖、按币去重保留最新一则，解析币名、现价、短线涨幅、持仓变化、资金费率、RSI、已离底涨幅和信号行。
   信号只有四类：观望、派发做空、空单失效·观望、周期延续。
   **局限：帖子不给入场价、止损、止盈，大部分是观望或派发做空，很多币 RSI 84–95 超买、资金费率高、已经涨了 30%+。所以 TG 只做过滤/否决和共振，不单独触发做多或做空。**
   规则：
   - 观望 / 空单失效·观望：得 0 分，无交易信号。
   - 派发做空：拦截该币的多单，TG 单独不开空；只有当别路已为同一币判定出做空时，才算做空共振 +10。
   - 做多拦截线：资金费率绝对值 ≥ 0.001、RSI ≥ 85、已离底 ≥ 35%，任一触发即拦截多单。
   - 共振 +10：TG 信号既不是派发做空、也不是观望类，且未被拦截线拦住、同一币已在趋势信号列表里时才给（实际主要是“周期延续”类信号；TG 帖子大多是山寨币，BTC/ETH 很少在 TG 里出现，所以共振很少触发）。

## 统一格式与共振打分

每路结果统一成：

```json
{"symbol": "BTCUSDT", "sources": ["trend-klines"], "direction": "LONG",
 "price": 46067.9, "btc_cooperates": false, "score": 50, "reason": "..."}
```

打分：过本源过滤 +50；每多一路来源 +30；TG 共振 +10；上限 100。
同一个币出现在 2 路以上时排得更靠前。
1h 与 4h 趋势不同向、TG 拦截线触发的币不可开单，原因写在 `reason` 里。

## 风控规则（只做模拟）

- 单笔风险 = 当时本金的 1%；仓位由止损距离倒推。
- BTC/ETH 最多只持 **1 个模拟仓**。
- BTC/ETH 永续：止损/止盈按近期摆动高低点定，盈亏比 ≥ 1:2 才开；
  可以加杠杆，但杠杆只是按风险倒推算出来的倍数，绝不因加杠杆放大风险。
  止盈分两档：TP1 卖一半，TP2 全平。

## 实盘下单功能（v1.4.0 已实现，默认关闭，只演练不发单）

**用户原话：先不下。所以出厂状态就是不发真单。** 下单函数 `execute_live_order()` 已实现币安 USDT 合约（`fapi.binance.com`）HMAC-SHA256 签名下单：先设杠杆，再市价开仓，再挂止损（STOP_MARKET 全平）和止盈（TP1 减半仓、TP2 全平）。

真发单必须同时满足四条，缺一不可：

1. `LIVE_TRADING=true`（默认 `false`）
2. `DRY_RUN=false`（默认 `true`；只要 `DRY_RUN=true` 就只演练、不发单）
3. `BINANCE_API_KEY` + `BINANCE_API_SECRET` 都已由用户自己在 Render 环境变量里设好
4. 信号确认：做多需 `btc_cooperates=true` 且 `eligible_to_open=true`；做空需 `short_trend_aligned=true` 且 `eligible_to_open=true`

安全守卫（写在代码里）：

- 白名单：**BTCUSDT / ETHUSDT / SOLUSDT / XRPUSDT / DOGEUSDT**。Meme BSC 土狗不在币安合约上线，任何其他币一律不走实盘，只能记模拟单。各币最小名义按币安实际值：BTC 50、ETH 20、SOL/XRP/DOGE 5 USDT；步长 BTC 0.001、ETH 0.001、SOL 0.01、XRP 0.1、DOGE 1。
- 单笔风险 = 本金的 1%，名义仓位 = 风险 / 止损幅度；RR < 1:2、名义价值 < 5 USDT、所需杠杆 > 5x 的一律不开。
- 最多只持 **1 个实盘仓**。
- **本服务不实现提现**，没有任何提现调用。币安 Key 请只开合约权限、禁止提现、绑定 Render 出口 IP 白名单。
- Key / Secret 只从环境变量读，绝不写进代码、仓库、日志；日志里只记接口路径和币种。

接口：

| 端点 | 说明 |
|---|---|
| `POST /trade/dry-run` | 演练下单：只算预览（数量、名义价值、杠杆、RR），不发任何请求、不记仓。入参：`symbol`、`side`（LONG/SHORT）、`entry`、`stop`、`tp1`、`tp2`、`equity_usdt`（默认 5.0） |
| `POST /trade/live` | 实盘下单入口：默认被挡住，只有上面四条全满足才真发单，否则只返回预览/拒绝 |

以后想开启时（用户自己决定、自己操作）：在 Render 环境变量里把 `LIVE_TRADING` 设为 `true`、把 `DRY_RUN` 设为 `false`，再填 `BINANCE_API_KEY` / `BINANCE_API_SECRET`（合约权限、禁止提现、绑 IP 白名单）。**开启前请先用小资金、并在 `/trade/dry-run` 上反复演练；一旦开启，`POST /trade/live` 就会真花钱。**

## 接口

| 端点 | 说明 |
|---|---|
| `GET /health` | 服务是否正常，含 `live_trading` / `paper_only` / `dry_run` 状态 |
| `GET /signals` | 实时跑两路检查，返回统一信号列表、两路是否正常、BTC 是否配合、可开几单、被挡下几单及原因、跳过/报错的路（只读信号，默认不下单） |
| `GET /paper` | 读取 SQLite 模拟信号、持仓、已平仓交易和事件记录 |
| `POST /trade/dry-run` | 演练下单，只算预览，不发单 |
| `POST /trade/live` | 实盘下单入口，默认被挡住（见上） |
| `POST /webhook/signal` | 本地 Trend Workbench 直推信号入口（v1.7.0），密钥认证，默认纸面模式 |
| `POST /webhook/signal` | 本地 Trend Workbench 直推；OKX 动态 USDT-SWAP 币种通过风控后自动创建模拟仓 |
| `POST /paper/engine/run` | Worker 专用模拟仓管理接口，需要 `X-Paper-Engine-Token` |

## Webhook 直推（v1.7.0，本地工作台 → Render，不经 Telegram）

本地工作台出信号后，不用等 Render 每分钟去拉 K 线、也不用经过 TG 频道，
直接推给 Render。推送器在 `local-sender/` 里（`sender.py` + `README.md`，
用法见那个目录的说明），每轮查本地工作台 `http://127.0.0.1:43127` 的
BTC/ETH 1h/4h K 线，1h 与 4h 同向、且价格刚突破最近 20 根摆动高/低点时才推。

推送格式（JSON，密钥只放请求头，不进请求体）：

```json
{"symbol": "BTCUSDT", "direction": "long", "price": 47096.6,
 "source": "trend-workbench", "ts": "2026-12-07T11:40:00Z",
 "id": "tw-btcusdt-long-493123"}
```

请求头二选一：`X-Webhook-Secret: <密钥>` 或
`Authorization: Bearer <密钥>`。

Render 端收到后依次校验：

1. 密钥：Render 环境变量 `SIGNAL_WEBHOOK_SECRET` 没设 → 端点关闭，返回 503；
   密钥不对或没给 → 401。比较用 `hmac.compare_digest`。
2. 字段：只接受 BTCUSDT / ETHUSDT / SOLUSDT / XRPUSDT / DOGEUSDT，`source` 须为 `trend-workbench`，
   `direction` 只接受 long/short，`price` 须大于 0，缺 `id` 返回 400。
3. 去重：同一 `id` 1 小时内重复推送返回 `duplicate: true`，不重新下单。
4. 新鲜度：`ts` 超过 5 分钟视为过期，返回 400。
5. 趋势与止损：先拉同一批 K 线（跟 `/signals` 同源），BTC 不配合做多不开、
   趋势不同向不开；止损按最近 20 根摆动高低点定，TP1 = 1R、TP2 = 2R（RR = 1:2）；
   再走同一套守卫：RR < 1:2 不开、名义价值 < 5 USDT 不开、杠杆 > 5x 不开、
   已有 1 个实盘仓不开。手续费按币安 VIP0 吃单进出合计 0.10% 名义价值估算，
   记在返回的 `fee_estimate_usdt` 里。
6. 模式：默认纸面模式（`LIVE_TRADING=false` 或 `DRY_RUN=true`）只记录候选，
   返回 `mode: "paper"`，不发真单；候选显示在 `GET /signals` 的 `webhook`
   字段里（`webhook.candidates`，最多 20 条）。实盘开启时才走已有的
   `execute_live_order()`，不另开下单路径。

### 密钥怎么设（用户自己操作，绝不要发在聊天里、不要写进代码）

密钥叫 `SIGNAL_WEBHOOK_SECRET`，**Render 和本地要设成同一个值**：

- Render：Render 后台 → Web Service → Environment → Add Environment Variable，
  Key 填 `SIGNAL_WEBHOOK_SECRET`，Value 填你自己定的一个长随机字符串
  （32 位以上的字母数字组合）。
- 本地：同一个值只填进 Muse 的安全表单（custom.gongzuo 连接），由
  `~/workspace/custom-connectors/custom.gongzuo/bin/gongzuo.py` 在发请求时
  注入 `X-Webhook-Secret` 请求头。`local-sender/sender.py` 不再读环境变量
  密钥，密钥原文不落盘、不进日志、不进聊天。

没设密钥时 Render 端 `/webhook/signal` 直接返回 503；密钥对不上时返回 401，
两边都不会发信号、不会下单。

## 本地运行

```bash
cd render-signal-service
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn main:app --host 127.0.0.1 --port 8000
```

再开一个终端测：

```bash
curl -s http://127.0.0.1:8000/health
curl -s http://127.0.0.1:8000/signals
curl -s http://127.0.0.1:8000/paper
# 演练下单（只算预览，不发单；示例用本金 1000 USDT，止损约 2.2%，RR 约 2.7）
curl -s -X POST http://127.0.0.1:8000/trade/dry-run -H 'Content-Type: application/json' \
  -d '{"symbol":"BTCUSDT","side":"LONG","entry":46000,"stop":45000,"tp1":47500,"tp2":48700,"equity_usdt":1000}'
# 实盘入口默认被挡住（未传信号确认、未开开关时只返回拒绝，不发单）
curl -s -X POST http://127.0.0.1:8000/trade/live -H 'Content-Type: application/json' \
  -d '{"symbol":"BTCUSDT","side":"LONG","entry":46000,"stop":45000,"tp1":47500,"tp2":48700,"equity_usdt":1000,"btc_cooperates":true,"eligible_to_open":true}'
```

## 部署到 Render（512 MB）

Render 建一个 **Web Service**，选 **512 MB** 实例，Python 环境，单实例：

- Build Command：`pip install -r requirements.txt`
- Start Command：`uvicorn main:app --host 0.0.0.0 --port $PORT --workers 1`
- 不需要 Node，不需要上传 Trend Workbench 文件夹，不需要用户电脑跑任何脚本。也不需要 AVE_API_KEY——Meme 那路已移除，Render 环境变量里如果还留着它可以删掉。

环境变量（全部是可选的，都由用户自己在 Render 后台设置，**绝不要在聊天里发、不要写进代码**）：

| 变量 | 必填？ | 说明 |
|---|---|---|
| `LIVE_TRADING` | 否，默认 `false` | 保持 `false` 就是只做模拟；改 `true` 还要同时把 `DRY_RUN` 设 `false` 并填币安 Key 才真发单，见上面实盘下单说明 |
| `DRY_RUN` | 否，默认 `true` | `true` 时只演练、不发单；只有用户自己决定下真单时才设为 `false` |
| `SIGNAL_WEBHOOK_SECRET` | 否，未设则 webhook 关闭 | v1.5.0 本地直推的共享密钥，Render 和本地设成同一个长随机字符串；本地侧只进 Muse 安全表单（custom.gongzuo），绝不要发在聊天里、不要写进代码 |
| `BINANCE_API_KEY` | 否 | 只有用户自己决定开启实盘时才需要；默认不需要 |
| `BINANCE_API_SECRET` | 否 | 同上；只开合约权限、禁止提现、绑定 Render 出口 IP 白名单 |
| `PAPER_LEDGER` | 否 | 模拟盘账本路径，Render 上默认不存在，`/paper` 返回空仓 |

512 MB 上能跑什么、跳过什么：

- **Telegram**：公开网页，Render 上直接拉，无需登录、无需 token。
- **BTC / ETH 趋势**：币安公开 K 线（主）> 币安 vision > OKX 公开 K 线 > Kraken 公开 OHLC，Render 上按顺序逐个尝试，无需 Key、无需 Node。
- 内存：无大缓存、无后台线程，单 worker，512 MB 足够；不要把 worker 数调大。

## 它不做什么

- 默认不下币安真单、不连钱包、不花真钱、不读不存币安 API Key / Secret，不实现提现。**v1.4.0 的下单函数已实现，但默认 `LIVE_TRADING=false` + `DRY_RUN=true`，出厂就是只演练不发单；只有用户自己在 Render 改了这两个开关并填了币安 Key 才会真发单。**
- 不需要用户电脑：两路检查都在服务端跑，用户的 iPhone 只需要打开服务地址看结果。
- 不承诺收益：没有合格信号时就空仓等待，`eligible_to_open` 为空是正常结果。


## v1.6.0 本地信号链路说明

Muse/Trend Workbench 必须实际启动并产生本地行情/信号；watchdog 只能监控并尝试启动工作台，不能在电脑关机或网络断开时替代它。sender 推送失败时会暂存信号并在后续周期补送，最长 4 分钟；Render 超过 5 分钟的信号仍会拒绝。Render 自身公开行情轮询与模拟盘独立运行，不依赖本地 Muse。

## v1.7.0 新增 SOL / XRP / DOGE 纸面演练

白名单从 BTC/ETH 扩大到 BTC/ETH/SOL/XRP/DOGE，只为纸面演练，实盘开关仍默认关闭。

- 同一套规则：1h 与 4h 同向、价格突破近期高/低点、止损/止盈按摆动高低点定、RR >= 1:2、单笔风险 1%、最多 1 仓、TP1 卖一半 TP2 全平；做多要求 BTC 配合（1h 涨、4h 不跌），BTC 不配合时多单不列为可开。
- 各币最小名义与步长按币安实际值：BTC 50 USDT / 0.001、ETH 20 / 0.001、SOL 5 / 0.01、XRP 5 / 0.1、DOGE 5 / 1。15 USDT 本金、止损 1% 时 SOL/XRP/DOGE 能开，ETH/LINK 类要止损 0.5% 才够，BTC 任何止损都开不了。
- 本地 sender 也推这三个币（`local-sender/sender.py` 的 SYMBOLS），webhook 同样接受。
- 5 USDT 模拟盘不受影响，仍只做 BTC/ETH；新币信号出现在 `/signals` 里也不会被模拟盘开仓。


## v1.8.0：自动模拟交易升级（重要）

本版本保留原有 `POST /webhook/signal` 地址、`X-Webhook-Secret` 认证和原始信号字段。
通过原有趋势、BTC 配合、摆动止损、RR、仓位、最小名义和杠杆规则的信号，会直接创建 SQLite 模拟仓；Webhook 返回 `paper_trade_opened` 表示是否真正开仓。HTTP 200 只代表请求被处理，若风控拒绝或已有仓位，`paper_trade_opened` 仍为 false，并在 `paper_result.reason` 说明原因。

模拟仓由 `/paper/engine/run` 按最新 1h 收盘价管理：止损全平、TP1 平一半、TP2 平剩余仓位。该版本按定时读取到的收盘价触发，不是交易所逐笔成交或 K 线盘中触发，回测/模拟结果会有偏差。手续费按双边各 0.05% 估算。

### Render Web Service 配置

- Build Command：`pip install -r requirements.txt`
- Start Command：`uvicorn main:app --host 0.0.0.0 --port $PORT --workers 1`
- 免费实例无需 Persistent Disk；默认 SQLite 路径为 `/tmp/paper-trading.sqlite3`（临时存储，重启/重新部署后可能丢失）
- 环境变量：
  - `PAPER_DB_PATH=/tmp/paper-trading.sqlite3`
  - `SIGNAL_WEBHOOK_SECRET`：沿用现有值，不要更换，除非同时更新 Muse 安全连接器
  - `PAPER_ENGINE_TOKEN`：新建至少 32 位随机值，仅配置在 Render Web Service 和 Worker，不要放在 Muse Sender 或聊天中
  - `AI_CAPITAL_USDT=15`（按当前模拟资金设置，可按用户确认调整）
  - `LIVE_TRADING=false`、`DRY_RUN=true`（代码另有强制硬锁）

### Render Background Worker

若你的 Render 套餐不支持 Background Worker，不能依赖该 Worker 持续管理持仓；免费实例可先手动调用 `/paper/engine/run` 做功能检查。需要自动定时管理仓位时，再配置可用的定时任务/Worker。

- Build Command：`pip install -r requirements.txt`
- Start Command：`python worker.py`
- 环境变量：`APP_URL=https://你的WebService域名.onrender.com`、`PAPER_ENGINE_TOKEN=与WebService相同的随机值`、`ENGINE_INTERVAL_SECONDS=60`

Worker（如套餐支持）只调用受令牌保护的 `/paper/engine/run`。

### 安全与已知限制

- v1.8.0 的 `_live_trading_status()` 已代码级强制 `live_trading=false`、`paper_only=true`；即使环境变量误设为开启，自动路径也不会转为实盘。
- 模拟开仓仍遵守 1% 风险预算、币种白名单、最小名义价值、最多 5x、RR 至少 1:2 等既有规则。15 USDT 模拟资金可能导致 BTC/ETH 信号因最小名义价值不足而被拒绝，这是预期风控，不应绕过。
- 目前本地 Sender 产生的 `source=trend-workbench` 信号，Render 仍会使用 Render 获取的行情趋势进行二次校验；Muse 本地 API 并未被 Render 直接访问。
- Worker 每轮使用 Render 拉取的公开行情 1h 最近收盘价管理模拟仓。若行情接口不可用，本轮不会更新仓位。
- 请先在独立测试服务部署并确认 `/health` 版本 1.8.1、`/paper` 返回 SQLite 状态、Webhook 回执出现 `paper_trade_opened` 字段，再替换现有服务。


## v1.8.2 OKX-first full USDT perpetual paper mode

- Tradable universe is discovered dynamically from OKX public SWAP instruments: live, USDT-settled linear perpetuals only.
- OKX closed candles are the only market-data source. If OKX is unavailable, new entries are blocked; no Binance fallback is queried.
- Webhook accepts normalized `BASEUSDT` or `BASE-USDT-SWAP` symbols only when present in the OKX universe.
- Contract sizing uses OKX `ctVal`, `ctValCcy`, `lotSz`, and `minSz`; paper PnL quantity is converted to base-asset units.
- `/market/universe` lists the dynamic OKX-only market pool.
- Paper worker fetches marks only for currently open positions. If OKX fails, it does not invent a price.
- `/trade/live` is hard-rejected in code. No live order path is enabled in this release.
- This release still allows one open paper position globally, preserving the existing risk guard.


### Local Sender full-universe scan

- `TREND_SYMBOLS=ALL` is the default: the sender reads `/market/universe` from Render and rotates through the complete OKX USDT-SWAP universe.
- `SYMBOL_SCAN_BATCH=20` controls how many symbols are checked per sender run (1-100). At a one-minute schedule, 20 symbols/run means a pool of 200 symbols is revisited about every 10 minutes.
- Set `TREND_SYMBOLS=BTCUSDT,ETHUSDT` to pin a smaller list. Workbench must support the requested symbol in `/api/candles`; unsupported symbols are logged and skipped.


## v1.8.3 修复

- **模拟仓自动平仓**：服务启动后内置后台线程，每 60 秒（`PAPER_ENGINE_INTERVAL`，最小 20）自动检查止损/TP1/TP2，不再需要 `PAPER_ENGINE_TOKEN` 和外部 Worker。要关闭设 `PAPER_ENGINE_AUTORUN=false`。`worker.py` 和 `/paper/engine/run` 仍保留，可有可无。
- **恢复 `GET /`（看板）、`GET /health`、`GET/POST /settings`**。`POST /settings` 需要环境变量 `ADMIN_TOKEN`，请求头 `X-Admin-Token`。
- **/tmp 不持久**：`/health` 和 `/paper` 新增 `paper_db_persistent` 字段。Render 免费版没有 Persistent Disk，重启/重新部署会清空模拟历史；要保留，挂磁盘并把 `PAPER_DB_PATH` 指到磁盘路径（如 `/data/paper-trading.sqlite3`）。
- 实盘下单仍然硬锁，这是 v1.8.2 的设计，本版未改动。


## v1.9.0：OKX 实盘自动下单（默认仍是模拟）

**自动入口就是 `POST /webhook/signal`**：本地工作台推来哪个币的信号，通过风控后就在 OKX 给哪个币真实下单；没有信号就不下单。

开启实盘需要同时满足（缺一就只做模拟，不会发真单）：

| 环境变量 | 值 |
|---|---|
| `LIVE_TRADING` | `true` |
| `DRY_RUN` | `false` |
| `OKX_API_KEY` / `OKX_API_SECRET` / `OKX_API_PASSPHRASE` | 你的 OKX API（只开交易权限，**禁止提现**，绑定 Render 出口 IP） |
| `OKX_DEMO` | 可选，`true` 走 OKX 模拟盘环境（用模拟盘 API Key）。**强烈建议先用它联调** |
| `NEXUS_TRADE_CONFIRMATION_TOKEN` | 可选，设了才能用手动入口 `POST /trade/live`（请求头 `X-Trade-Confirmation-Token`） |

下单流程（逐信号）：风控（趋势同向、BTC 配合、RR≥1:2、1% 风险、杠杆≤5x）→ 查 OKX 账户是否已有持仓（有就不开，最多 1 仓）→ 本金取 `AI_CAPITAL_USDT` 与 OKX 真实可用 USDT 的较小值 → 设杠杆（逐仓）→ 市价开仓 → 挂两张 OCO 保护单（TP1 平一半、TP2 平余仓，止损覆盖两张）。**保护单挂失败会立即市价平仓**，不留裸仓。结果写进 `/paper` 的 events（`LIVE_OPENED` / `LIVE_FAILED`）。

随时停止：把 `LIVE_TRADING` 改成 `false`（或 `DRY_RUN` 改成 `true`）即可，已开的仓位和保护单留在 OKX，需要你在 OKX 上自己处理。

注意：
- 实盘仓位和保护单由 OKX 管理，`/paper` 页面的模拟平仓引擎不管它们。
- 币安 Key 不再使用，可以从 Render 删掉。
- 逐信号的 `id` 去重写在数据库里；Render 免费版 `/tmp` 重启会清空，重启后同一 id 在 5 分钟内重推理论上可能重复下单，但 OKX 有持仓检查兜底。


## v1.9.1：网页实盘入口 + OKX 手续费 + 可选 AI 额度

- **网页实盘入口**：看板新增「实盘入口（OKX）」面板，填管理令牌后可一键开启/关闭实盘（`POST /live/switch`）。开启要求 Render 已配齐 `OKX_API_KEY / OKX_API_SECRET / OKX_API_PASSPHRASE`；Key 永远只放环境变量，不在网页输入。不再需要 `LIVE_TRADING` 环境变量（设了只作初始值），环境变量 `DRY_RUN=true` 仍可强制只演练。
- **管理令牌**：环境变量 `NEXUS_ADMIN_TOKEN`（兼容 `ADMIN_TOKEN`），开关和改额度都要它。
- **AI 可控金额**：看板「AI 可用资金」新增 5/10/15/20/50/100 U 快捷按钮，也可输入任意额度（0.01–100000）。下单时取「该额度」与「OKX 可用 USDT」的较小值，仓位仍按 1% 风险、5x 杠杆上限计算。
- **OKX 手续费**：用 `/api/v5/account/trade-fee` 取账户真实 taker/maker 费率（缓存 10 分钟）算往返手续费；`GET /fees?symbol=BTCUSDT` 可查看。没配 Key 时退回 0.05% 假设值并标明。实盘成交后返回真实开仓手续费 `entry_fee_usdt`。
- 删除不再使用的 `fee_engine.py`（币安手续费），币安环境变量可全部删除。
- 开关和额度保存在 `NEXUS_SETTINGS_PATH`；Render 免费版重启会丢，丢后回到环境变量 `AI_CAPITAL_USDT` 的值且实盘关闭。需要长期记住，请挂持久磁盘。
