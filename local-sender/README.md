# 本地推送器 — Trend Workbench 直推 Render（v1.5.0）

这个小脚本只做一件事：每轮查本地工作台的 BTC/ETH 1 小时 / 4 小时 K 线，
1 小时与 4 小时同向、且价格刚突破最近 20 根摆动高/低点时，
才把信号推给 Render 的 `POST /webhook/signal`。不经过 Telegram 中转下单。

## 先决条件

1. 本地 Trend Workbench 在跑，地址默认 `http://127.0.0.1:43127`
   （就是 `node server.mjs --port 43127` 起来的那个）。
2. Render 上已经部署了 v1.5.0 的服务（`https://gongzuo-d1fc.onrender.com`）。

## 密钥怎么设（最重要）

密钥叫 `SIGNAL_WEBHOOK_SECRET`，**两边要设成同一个值**，但这个值
**绝不要写进代码、不要发在聊天里、不要提交到 GitHub**：

- Render 那边：Render 后台 → 你的 Web Service → Environment →
  Add Environment Variable，Key 填 `SIGNAL_WEBHOOK_SECRET`，
  Value 填你自己定的一个长随机字符串（比如 32 位以上的字母数字组合）。
- 本地这边：运行脚本前在终端里设环境变量，不要写进文件：

```bash
export SIGNAL_WEBHOOK_SECRET='你自己定的那个长随机字符串'
```

没设密钥时脚本直接退出，不发任何请求；Render 那边没设密钥时
`/webhook/signal` 直接返回 503，端点是关闭的。

## 怎么跑

```bash
cd render-signal-service/local-sender
python3 sender.py
```

每轮只查一次、只在有信号时推送。没有信号、方向没变、1 小时内
已经推过同一个币同一个方向时，都不重复推送。

挂定时任务每 1 分钟跑一轮（跟 5U 模拟盘同频）：

```bash
* * * * * SIGNAL_WEBHOOK_SECRET='你自己定的那个长随机字符串' /usr/bin/python3 /home/hatch/workspace/render-signal-service/local-sender/sender.py >> /tmp/tw-sender.log 2>&1
```

注意：定时任务那行里的密钥只留在本机 crontab 里，绝不要提交到仓库。

## 信号规则（跟 Render 端同一套）

- 只推 BTCUSDT / ETHUSDT，Meme 币不推（币安合约上没有，下不了单）。
- 1 小时与 4 小时同向才算：1 小时最近收盘价高于 20 根前、4 小时
  最近收盘价不低于 20 根前 → 做多；反过来 → 做空。
- 还要刚突破：做多要最新收盘价高于最近 20 根最高收盘价，
  做空要最新收盘价低于最近 20 根最低收盘价。
- 推送内容：`symbol`、`direction`（long/short）、`price`、
  `source: "trend-workbench"`、`ts`（ISO 时间戳）、`id`
 （每小时一个，Render 端 1 小时内去重）。

## Render 端收到后会做什么

- 先验密钥、验时间戳（超过 5 分钟视为过期）、验去重。
- 按最近 20 根摆动高低点算止损，TP1 = 1R、TP2 = 2R（RR = 1:2）。
- 再走同一套守卫：BTC 不配合做多不开、趋势不同向不开、
  RR < 1:2 不开、名义价值 < 5 USDT 不开、杠杆 > 5x 不开、
  已有 1 个实盘仓不开。
- 默认纸面模式（`LIVE_TRADING=false` 或 `DRY_RUN=true`）：
  只记录候选，显示在 `GET /signals` 的 `webhook` 字段里，不发真单。
- 实盘开启（`LIVE_TRADING=true` 且 `DRY_RUN=false` 且币安 Key 齐全）
  时才走已有的实盘下单函数，别的下单路径一律没有。

## 工作台挂了怎么办

脚本只记一条日志就正常退出，不死循环、不重试、不发信号，
下一轮定时任务再来。工作台本身 90 秒没窗口就自动退出，
所以跑这个脚本前先确认工作台在跑。

## 看门狗 watchdog.py（v1.5.0 补丁，2026-12-07 12:35 CST）

`watchdog.py` 每分钟跑一轮：先查工作台 `/health`，挂了就重启
（`node server.mjs --port 43127`），再跑一轮 `sender.py`。
密钥只从环境变量读，脚本里绝不写密钥；没设密钥时只保活工作台、不推送。
挂定时任务（每 1 分钟，密钥由用户自己填进本机 crontab，绝不提交到仓库）：

```bash
* * * * * SIGNAL_WEBHOOK_SECRET='你自己定的那个长随机字符串' /usr/bin/python3 /home/hatch/workspace/render-signal-service/local-sender/watchdog.py >> /tmp/tw-watchdog.log 2>&1
```

## 已知问题：live K 线会挂起（2026-12-07 12:35 CST 实测）

本机上 `/api/candles` 会挂起超过 25 秒（工作台现拉币安行情，
本机到币安的路由不稳），`sender.py` 原先只用这一路、15 秒超时，
等于每轮都失败、永远推不出信号。已改成：live 失败就退到
`/api/cached-candles`，但缓存必须够新鲜才用（1h 最多 2 小时旧、
4h 最多 5 小时旧），太旧就拒推，绝不拿几小时前的旧突破当刚发生的
信号推。实测当时缓存最后根已是 2.6 小时前，所以被正确拒推。
兜底不变：Render 本来每分钟就自己拉一次 BTC 趋势，不靠本地推
也能出信号，本地推只是多一路。
