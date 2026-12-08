# NEXUS QUANT v1.9.5 — OKX only / Supabase PostgreSQL persistence

本版本基于用户上传的 `gongzuo-main 3.zip`（原始项目 v1.9.3）修改。交易市场仍仅使用 OKX USDT 线性永续合约；模拟交易账本现支持 Supabase PostgreSQL，未配置数据库时继续兼容 SQLite 本地开发。

## 数据持久化（本次改动）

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
python -m unittest discover -s tests -p 'test_v181.py' -v
python -m unittest discover -s tests -p 'test_v193.py' -v
```
