# render-signal-service — 三路信号统一服务（512 MB Render 版）

只做信号统一和模拟记录，**默认不下真单、不连钱包、不花真钱**。纯 Python，无 Node、无本地服务、无子进程，Render 512 MB 单实例可正常运行。

当前版本：**v1.3.2**。三路信号源：AVE BSC 热榜（MemeRadar 等价源）、币安公开 K 线（BTC/ETH 趋势，主）> OKX 公开 K 线 > Kraken 公开 OHLC、Telegram 频道四哥AI监控（@binanceai888）。

## 512 MB 版改了什么

上一版在本地跑，要调本地 AVE helper 脚本、还要启动 Node 的 Trend Workbench 服务，Render 上没有这两个东西，Node 也太重，放不进 512 MB。这一版全部改成 Python 直调公开 HTTP 接口：

| 原来 | 512 MB 版 |
|---|---|
| 本地 `ave.py` 脚本调 AVE 热榜 | 直调 `GET https://prod.ave-api.com/v2/tokens/trending?chain=bsc&current_page=1&page_size=100`，请求头 `X-API-KEY` 只从环境变量 `AVE_API_KEY` 取 |
| 本地 Node 启动 Trend Workbench 查 K 线 | 优先级：币安 `GET https://api.binance.com/api/v3/klines?symbol=BTCUSDT&interval=1h&limit=100`（主）→ 币安 vision `GET https://data-api.binance.vision/api/v3/klines`（备）→ OKX 公开 K 线 `GET https://www.okx.com/api/v5/market/candles?instId=BTC-USDT&bar=1H&limit=100`（同理 4H、ETH-USDT）→ Kraken 公开 OHLC `GET https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=60`（同理 240、ETHUSD），均无需 Key；按顺序逐个尝试，第一个成功即用 |
| Telegram 频道信号 | 直调公开网页 `https://t.me/s/binanceai888`，无需登录、无需 Bot API、无需 token，只做过滤/否决和共振 |

`requirements.txt` 只有三行：`fastapi`、`uvicorn`、`requests`。没有大包、没有后台线程、没有大内存缓存，每次请求现拉现算、用完即丢，单 worker 运行。

## 它统一了哪三路信号

1. **MemeRadar 等价源：AVE BSC 热榜（直调）**
   过滤：市值 10000–150000 USDT（优先 20000–80000）、池子 ≥ 3000 USDT、年龄 ≥ 5 分钟；
   再过 AlphaTrader 二筛：5 分钟涨幅为正、1 小时不跌、买卖税各 ≤ 5%、5 分钟成交持续活跃。
   Meme 现货只做多、永远无杠杆。
   **没设 `AVE_API_KEY` 时这路跳过**，记入 `errors` / `skipped`，服务继续跑另外两路，不会因此失败，也不会去索要密钥。
2. **BTC / ETH 趋势：币安公开 K 线（主）> OKX 公开 K 线 > Kraken 公开 OHLC（备，替代 Trend Workbench）**
   BTC 配合 = 1 小时最近收盘价高于 20 根前收盘价，且 4 小时最近收盘价不低于 20 根前收盘价；
   否则 BTC 不配合，Meme 新多单全部不开。两个收盘价都写在 `/signals` 返回的 `trend.btc.h1` / `h4` 里。
   优先级 v1.3.2：1) `api.binance.com`，2) `data-api.binance.vision`，3) OKX，4) Kraken，
   按顺序逐个尝试，第一个成功即用，实际用的是哪一路写在 `/signals` 返回的 `trend.endpoint_used` 里。
   币安放第一是因为下单在币安，价格与币安一致；OKX/Kraken 只是币安在 Render 上
   被地区限制时的兜底：`api.binance.com` 在 Render 上常返回 451 地区限制，
   `data-api.binance.vision` 在 2026-12-07 线上实测返回 418 I'm a teapot，两路都可能被挡，
   挡住时自动往后走 OKX/Kraken，不会让 BTC 趋势直接变未知。
   OKX 返回最新在前、Kraken 返回已按时间正序、币安返回已按时间正序，代码统一按时间正序取收盘价，配合规则不变。
   OKX K 线查不到 BSC 土狗，只负责 BTC / ETH 趋势，不用它搜 Meme 合约或中文名。
   请求失败时跳过这步、记入 `errors`，此时 BTC 趋势未知，Meme 新单按保守规则不开。
3. **Telegram 频道：四哥AI监控（@binanceai888，公开频道）**
   直调公开网页 `https://t.me/s/binanceai888`，无需登录、无需 Bot API、无需 token。
   每次取最近 20 条信号帖、按币去重保留最新一则，解析币名、现价、短线涨幅、持仓变化、资金费率、RSI、已离底涨幅和信号行。
   信号只有四类：观望、派发做空、空单失效·观望、周期延续。
   **局限：帖子不给入场价、止损、止盈，大部分是观望或派发做空，很多币 RSI 84–95 超买、资金费率高、已经涨了 30%+。所以 TG 只做过滤/否决和共振，不单独触发做多或做空。**
   规则：
   - 观望 / 空单失效·观望：得 0 分，无交易信号。
   - 派发做空：拦截该币的多单，TG 单独不开空；只有当别路已为同一币判定出做空时，才算做空共振 +10。
   - 做多拦截线：资金费率绝对值 ≥ 0.001、RSI ≥ 85、已离底 ≥ 35%，任一触发即拦截多单。
   - 共振 +10：TG 信号既不是派发做空、也不是观望类，且未被拦截线拦住、同一币已在 Meme 过门列表里时才给（实际主要是“周期延续”类信号）。

## 统一格式与共振打分

每路结果统一成：

```json
{"symbol": "ESPORTS", "sources": ["meme-radar"], "direction": "LONG",
 "price": 0.01105, "funding": 0.00121, "btc_cooperates": false, "score": 50, "reason": "..."}
```

打分：过本源全部过滤 +50；每多一路来源 +30；Meme 优先市值范围 +10；TG 共振 +10；上限 100。
同一个币出现在 2 路以上时排得更靠前。
24 小时涨幅 > 35%、BTC 不配合、TG 拦截线触发的币不可开单，原因写在 `reason` 里。

## 风控规则（只做模拟）

- 单笔风险 = 当时本金的 1%；仓位由止损距离倒推。
- Meme、BTC/ETH 两类同时最多只持 **1 个模拟仓**，共用名额。
- Meme 现货：止损 -10%，TP1 +20%（卖一半，剩余止损移到成本价），TP2 +40%（全平），永无杠杆。
- BTC/ETH 永续：止损/止盈按近期摆动高低点定，盈亏比 ≥ 1:2 才开；
  可以加杠杆，但杠杆只是按风险倒推算出来的倍数，绝不因加杠杆放大风险。

## 实盘开关（默认关闭）

- 默认 `LIVE_TRADING=false`，只记模拟信号，绝不调用任何币安下单接口，绝不读取任何币安 Key。`/health` 会返回 `live_trading: false, paper_only: true`。
- 用户自己在 Render 上把 `LIVE_TRADING=true` 后，仍需同时设置 `BINANCE_API_KEY` / `BINANCE_API_SECRET` 才算开启；缺任一 Key 则仍按模拟跑，并在 `/health` 里说明原因。
- **本服务不实现提现**，没有任何提现调用。即使开关开启，本版本也不会自动下单：`execute_live_order()` 只是一个带守卫的占位函数，返回未执行。真正的下单实现需用户看完代码、自行补齐（仅限合约权限、禁止提现、绑定 IP 白名单）并再次确认后才可启用。
- 任何 Key 都不要在聊天里发、不要写进代码、不要写进日志。

## 接口

| 端点 | 说明 |
|---|---|
| `GET /health` | 服务是否正常，含 `live_trading` / `paper_only` 状态 |
| `GET /signals` | 实时跑三路检查，返回统一信号列表、三路是否正常、BTC 是否配合、可开几单、被挡下几单及原因、跳过/报错的路（只读信号，默认不下单） |
| `GET /paper` | 只读当前模拟盘账本 `paper-trading-5u.md` 的状态（Render 上账本不存在则返回空仓） |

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
```

本地不设 `AVE_API_KEY` 时，Meme 路会跳过，这是正常的；设了才会跑 AVE 热榜。

## 部署到 Render（512 MB）

Render 建一个 **Web Service**，选 **512 MB** 实例，Python 环境，单实例：

- Build Command：`pip install -r requirements.txt`
- Start Command：`uvicorn main:app --host 0.0.0.0 --port $PORT --workers 1`
- 不需要 Node，不需要上传 Trend Workbench 文件夹，不需要 AVE helper 脚本，不需要用户电脑跑任何脚本。

环境变量（全部是可选的，都由用户自己在 Render 后台设置，**绝不要在聊天里发、不要写进代码**）：

| 变量 | 必填？ | 说明 |
|---|---|---|
| `AVE_API_KEY` | 否 | 设了才跑 Meme（AVE BSC 热榜）那路；不设该路跳过，TG + BTC 趋势照常跑 |
| `LIVE_TRADING` | 否，默认 `false` | 保持 `false` 就是只做模拟；改 `true` 也不会自动下单，见上面实盘开关说明 |
| `BINANCE_API_KEY` | 否 | 只有用户自己决定开启实盘、并看完代码自行实现下单后才需要；默认不需要 |
| `BINANCE_API_SECRET` | 否 | 同上 |
| `PAPER_LEDGER` | 否 | 模拟盘账本路径，Render 上默认不存在，`/paper` 返回空仓 |

512 MB 上能跑什么、跳过什么：

- **Telegram**：公开网页，Render 上直接拉，无需登录、无需 token。
- **BTC / ETH 趋势**：币安公开 K 线（主）> 币安 vision > OKX 公开 K 线 > Kraken 公开 OHLC，Render 上按顺序逐个尝试，无需 Key、无需 Node。
- **Meme（AVE）**：需要用户自己在 Render 环境变量里设 `AVE_API_KEY` 才跑；不设就跳过并记入 `errors` / `skipped`，服务照常启动、照常返回另外两路的结果。
- 内存：无大缓存、无后台线程，单 worker，512 MB 足够；不要把 worker 数调大。

## 它不做什么

- 默认不下币安真单、不连钱包、不花真钱、不读不存币安 API Key / Secret，不实现提现。
- 不需要用户电脑：三路检查都在服务端跑，用户的 iPhone 只需要打开服务地址看结果。
- 不承诺收益：没有合格信号时就空仓等待，`eligible_to_open` 为空是正常结果。
