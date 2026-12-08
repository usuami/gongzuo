# NEXUS QUANT v1.9.3 — OKX only / balanced risk

本版本以用户上传的 `gongzuo-main 2(1).zip` 为基线修改。只使用 OKX 在线 USDT 线性永续合约（SWAP），不调用 Binance 行情或下单接口。

## 本次确认的风控参数

- 单笔风险预算：策略授权本金的 **4%**。例如授权本金 10 USDT，单笔初始风险预算约 0.40 USDT。
- 杠杆上限：**20x**。这是上限，不是每笔固定 20x；实际杠杆由止损距离、合约规格和仓位大小决定。
- 最大同时持仓：**5 个**。模拟盘与实盘分别检查；同一合约已有持仓时拒绝重复开仓。
- 最低盈亏比：**1:2**。
- TP1：按 1R 目标平一半；TP2：按 2R 目标平剩余仓位（以策略生成的止盈价为准）。
- 所有合约数量根据 OKX `ctVal`、`lotSz`、`minSz`、`tickSz` 计算；行情或合约规则无法确认时拒绝开仓。

## 实盘开关

实盘下单代码路径可用，没有代码级硬锁，但**默认关闭**。实盘必须同时满足：

1. Render 已配置 `OKX_API_KEY`、`OKX_API_SECRET`、`OKX_API_PASSPHRASE`。
2. `DRY_RUN=false`。
3. 通过仪表盘「实盘入口（OKX）」输入管理令牌并人工开启开关。
4. 信号通过趋势、止损、盈亏比、最小合约数量、杠杆、余额、最大持仓数和同币去重检查。

建议先使用 OKX 模拟盘 API Key 并设置 `OKX_DEMO=true` 联调，验证账户持仓读取、开仓、OCO 止损止盈和保护单失败后的紧急平仓。不要把 API Key、Secret、Passphrase 或管理令牌发给任何人；API Key 只开必要的合约交易权限，禁止提现。

## Render 环境变量

先保持模拟模式：

| 变量 | 初始设置 | 说明 |
|---|---|---|
| `AI_CAPITAL_USDT` | `10` | 策略授权本金，不等于交易所余额 |
| `PAPER_DB_PATH` | `/tmp/paper-trading.sqlite3` | 免费 Render 临时目录；重启/重新部署可能丢失模拟账本 |
| `LIVE_TRADING` | `false` | 默认关闭实盘 |
| `DRY_RUN` | `true` | 默认只模拟；启用真实账户前需人工调整 |
| `OKX_DEMO` | `true` | 使用 OKX 模拟盘环境时开启；须配套模拟盘 API Key |
| `OKX_API_KEY` | 留空或填模拟盘 Key | 只放 Render 环境变量 |
| `OKX_API_SECRET` | 留空或填模拟盘 Secret | 只放 Render 环境变量 |
| `OKX_API_PASSPHRASE` | 留空或填模拟盘 Passphrase | 只放 Render 环境变量 |
| `NEXUS_ADMIN_TOKEN` | 自行生成强随机值 | 仪表盘管理操作令牌 |
| `NEXUS_TRADE_CONFIRMATION_TOKEN` | 自行生成强随机值 | 手动实盘接口的额外确认令牌 |
| `PAPER_ENGINE_TOKEN` | 自行生成强随机值 | Worker 调用模拟引擎的令牌 |

`LIVE_TRADING` 不是唯一开关；看板人工开关状态会保存在应用设置文件中。Render 免费实例重启后本地设置文件也可能丢失，因此重启后应重新检查 `/health`，确认仍处于预期模式。

我无法直接登录用户的 Render 账户替用户修改环境变量；需要用户在 Render Dashboard 的 Environment 页面自行设置。不要将任何密钥贴到聊天里。

## 主要接口

- `GET /health`：服务版本、实盘状态、模拟账本状态。
- `GET /market/universe`：OKX 在线 USDT 永续合约币池。
- `GET /signals`：趋势、Telegram 过滤与 webhook 候选信号。
- `GET /paper`：模拟账本、当前模拟持仓币种、方向、入场/现价、止损止盈、已实现和未实现盈亏。
- `POST /paper/engine/run`：Worker 模拟仓管理，需要 `X-Paper-Engine-Token`。
- `POST /trade/dry-run`：仅计算下单预览，不发送订单。
- `POST /trade/live`：手动实盘下单，需要 `X-Trade-Confirmation-Token`，并且实盘开关开启。
- `POST /live/switch`：管理面板开启/关闭实盘，需要 `X-Admin-Token`。
- `POST /webhook/signal`：本地 Trend Workbench 推送信号，需要 `SIGNAL_WEBHOOK_SECRET`。

## 持仓说明

仪表盘「模拟盘账本」显示的是本系统 SQLite 模拟仓，不等于 OKX 真实账户仓位。截图中曾显示 `MINAUSDT SHORT`、46 张；那只是截图当时的模拟仓状态。要确认当前是否仍持有，需查看部署后 `/paper` 的 `open_positions`。实盘持仓则以 OKX App/账户持仓页为准。

## 免费 Render 注意事项

免费实例没有持久磁盘时，`/tmp` 只适合临时模拟数据。实例重启、休眠恢复或重新部署可能导致模拟账本和本地实盘开关设置丢失。真实交易所仓位不会因为 Render 文件丢失而自动消失；务必以 OKX 账户为准，并在实盘运行时保持交易所端保护单有效。

## 本地检查

```bash
python -m py_compile main.py market_router.py worker.py
python -m unittest discover -s tests -v
```
